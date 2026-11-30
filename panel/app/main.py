from __future__ import annotations

import asyncio
import io
import os
import re
import secrets
import tarfile
from urllib.parse import quote
from datetime import datetime
from pathlib import Path

from typing import Annotated

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.auth import hash_password, verify_login_password, verify_password
from app.bootstrap import ensure_default_admin, ensure_local_node
from app.config import (
    APP_TITLE,
    DATA_DIR,
    QR_DIR,
    SESSION_COOKIE,
    SESSION_MAX_AGE,
    VLESS_CONFIG_DIR,
    is_agent_panel,
)
from app.services.local_clients import (
    count_grouped_local_clients,
    list_grouped_local_clients,
    load_local_client_urls,
)
from app.database import Base, engine, get_db
from app.deps import create_session_token, get_current_admin, get_optional_admin
from app.migrate import run_migrations
from app.models import AdminUser, AgentJob, Node, ProxyUser
from app.services.agent_queue import (
    create_delete_job,
    create_import_all_job,
    create_provision_job,
    create_uninstall_node_job,
    reclaim_stale_jobs,
    remote_uses_job_queue,
    wait_for_job,
)
from app.services.proxy_sync import apply_imported_clients
from app.services.agent_worker import start_agent_job_worker
from app.services.agent_script import render_agent_install_script
from app.services.autorenew_task import cert_autorenew_worker
from app.services.cert_actions import (
    reissue_new_domain,
    renew_certificates,
    sync_hysteria_from_le,
)
from app.services.certs import all_cert_status
from app.services.settings import get_settings
from app.services.master_sync import master_unregister_proxy_user
from app.services.master_url import get_master_public_url
from app.services.host_metrics import (
    apply_node_metrics,
    metric_level,
    metrics_missing,
    metrics_stale,
    persist_local_node_metrics,
    refresh_local_node_metrics,
)
from app.services.nodes_helpers import (
    apply_agent_public_ip,
    node_region_display,
    node_role_display,
    node_vpn_host,
)
from app.services.ports import port_status
from app.services.provision import (
    ProvisionResult,
    _extract_port_from_vless,
    _extract_uuid_from_vless,
    build_client_catalog_for_master,
    delete_local,
    delete_remote_client,
    ensure_qr_codes_for_user,
    provision_local,
    provision_pc_local,
    provision_remote,
    qr_png_path,
)
from app.services.cloudflare import (
    check_origin,
    ensure_dns_record,
    ensure_origin_rule,
    get_ssl_mode,
    get_zone,
    normalize_hostname,
    set_ssl_mode,
)
from app.services.cf_server import (
    cf_server_status,
    ensure_cf_server,
    write_cf_env,
)
from app.services.public_ip import detect_egress_public_ip
from app.security import (
    apply_security_headers,
    attach_csrf_cookie,
    client_ip,
    ensure_csrf_request_state,
    login_rate_limiter,
    normalize_login_username,
    validate_password_length,
    verify_csrf,
)

APP_DIR = Path(__file__).resolve().parent
REPO_PANEL = APP_DIR.parent
REPO_ROOT = REPO_PANEL.parent
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))
templates.env.autoescape = True
templates.env.globals["node_vpn_host"] = node_vpn_host
templates.env.globals["node_region_display"] = node_region_display
templates.env.globals["node_role_display"] = node_role_display
templates.env.globals["metric_level"] = metric_level
templates.env.globals["metrics_stale"] = metrics_stale
templates.env.globals["metrics_missing"] = metrics_missing

app = FastAPI(title=APP_TITLE)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")


async def require_form_csrf(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
) -> None:
    verify_csrf(request, csrf_token)


def _response_is_secure(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    return forwarded == "https"


@app.middleware("http")
async def panel_security_middleware(request: Request, call_next):
    ensure_csrf_request_state(request)
    response = await call_next(request)
    apply_security_headers(response)
    attach_csrf_cookie(response, request, secure=_response_is_secure(request))
    return response


@app.exception_handler(HTTPException)
async def panel_http_exception_handler(request: Request, exc: HTTPException):
    """Браузер → /login, API → JSON."""
    if exc.status_code in (401, 403) and not request.url.path.startswith("/api/"):
        if exc.status_code == 403 and "CSRF" in str(exc.detail):
            return RedirectResponse(url="/login?err=csrf", status_code=303)
        return RedirectResponse(url="/login", status_code=303)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.on_event("startup")
async def on_startup():
    Base.metadata.create_all(bind=engine)
    run_migrations()
    from app.database import SessionLocal

    db = SessionLocal()
    try:
        ensure_default_admin(db)
        ensure_local_node(db)
        get_settings(db)
    finally:
        db.close()
    asyncio.create_task(cert_autorenew_worker())
    if os.environ.get("VLESS_PANEL_RUN_AGENT_WORKER", "1") == "1":
        start_agent_job_worker()
    asyncio.create_task(_local_metrics_worker())


async def _local_metrics_worker() -> None:
    if is_agent_panel():
        return
    await asyncio.to_thread(persist_local_node_metrics)
    while True:
        await asyncio.sleep(15)
        await asyncio.to_thread(persist_local_node_metrics)


@app.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    admin: AdminUser | None = Depends(get_optional_admin),
    err: str | None = None,
):
    if admin:
        return RedirectResponse("/dashboard", status_code=303)
    error = None
    if err == "csrf":
        error = "Сессия формы истекла. Обновите страницу и войдите снова."
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "title": "Astra Digital — Control Panel", "error": error},
    )


@app.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(""),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    ip = client_ip(request)
    if login_rate_limiter.is_blocked(ip):
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "title": APP_TITLE,
                "error": "Слишком много попыток. Подождите 15 минут.",
            },
            status_code=429,
        )

    uname = normalize_login_username(username)
    if not uname or not validate_password_length(password):
        login_rate_limiter.record_failure(ip)
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "title": APP_TITLE,
                "error": "Неверный логин или пароль",
            },
            status_code=401,
        )

    admin = db.query(AdminUser).filter(AdminUser.username == uname).first()
    if not verify_login_password(password, admin.password_hash if admin else None):
        login_rate_limiter.record_failure(ip)
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "title": APP_TITLE,
                "error": "Неверный логин или пароль",
            },
            status_code=401,
        )

    login_rate_limiter.clear(ip)
    token = create_session_token(admin.id)
    resp = RedirectResponse("/dashboard", status_code=303)
    resp.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_MAX_AGE,
        secure=_response_is_secure(request),
        path="/",
    )
    return resp


@app.post("/logout")
def logout(request: Request, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    if not is_agent_panel():
        try:
            refresh_local_node_metrics(db)
        except Exception:
            db.rollback()
    nodes = db.query(Node).filter(Node.is_active.is_(True)).order_by(Node.name).all()
    master_url = get_master_public_url(request)
    if is_agent_panel():
        users_count = count_grouped_local_clients()
    else:
        users_count = db.query(ProxyUser).count()
    cert_data = all_cert_status()
    min_days = None
    for c in cert_data["certificates"]:
        if c.days_left is not None:
            min_days = c.days_left if min_days is None else min(min_days, c.days_left)
    hy = cert_data.get("hysteria")
    if hy and hy.days_left is not None:
        min_days = hy.days_left if min_days is None else min(min_days, hy.days_left)

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "nodes": nodes,
            "users_count": users_count,
            "cert_min_days": min_days,
            "cert_checked": cert_data["checked_at"],
            "is_agent": is_agent_panel(),
            "master_proxy_url": f"{master_url.rstrip('/')}/proxy",
        },
    )


def _node_metrics_api_row(n: Node, live_local=None) -> dict:
    row = {
        "id": n.id,
        "name": n.name or node_role_display(n),
        "role": node_role_display(n),
        "country": node_region_display(n),
        "agent_status": n.agent_status,
        "cpu": n.metric_cpu,
        "mem": n.metric_mem,
        "disk": n.metric_disk,
        "metrics_at": n.metrics_at.isoformat() + "Z" if n.metrics_at else None,
        "stale": metrics_stale(n),
        "missing": metrics_missing(n),
        "load_1": None,
        "mem_label": None,
        "disk_label": None,
    }
    if n.role == "local" and live_local is not None:
        row["load_1"] = live_local.load_1
        row["mem_label"] = (
            f"{live_local.mem_used_mb / 1024:.1f} / {live_local.mem_total_mb / 1024:.1f} GiB"
        )
        row["disk_label"] = (
            f"{live_local.disk_used_gb:.0f} / {live_local.disk_total_gb:.0f} GiB"
        )
    return row


@app.get("/api/v1/dashboard/node-metrics")
def api_dashboard_node_metrics(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    if is_agent_panel():
        raise HTTPException(404, "Not available on agent panel")
    live_local = None
    try:
        live_local = refresh_local_node_metrics(db)
    except Exception:
        db.rollback()
    nodes = db.query(Node).filter(Node.is_active.is_(True)).order_by(Node.name).all()
    return {"nodes": [_node_metrics_api_row(n, live_local) for n in nodes]}


def _node_by_agent_token(db: Session, token: str) -> Node | None:
    return db.query(Node).filter(Node.api_token == token).first()


def _agent_node_from_request(request: Request, db: Session) -> Node | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth.removeprefix("Bearer ").strip()
    if not token:
        return None
    return _node_by_agent_token(db, token)


@app.get("/nodes", response_class=HTMLResponse)
def nodes_page(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    created: int | None = None,
):
    nodes = db.query(Node).order_by(Node.country, Node.name).all()
    master_url = get_master_public_url(request)
    new_node = db.get(Node, created) if created else None
    local_country = None
    lf = DATA_DIR / "local-country.txt"
    if lf.is_file():
        local_country = lf.read_text().strip()
    if not local_country:
        loc = db.query(Node).filter(Node.role == "local").first()
        local_country = loc.country if loc else ""
    install_cmd = None
    if new_node and new_node.api_token:
        install_cmd = (
            f"curl -fsSL '{master_url}/api/v1/agent/install.sh?token={new_node.api_token}' | bash"
        )
    flash_ok = request.query_params.get("msg")
    flash_err = request.query_params.get("err")
    return templates.TemplateResponse(
        "nodes.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "nodes": nodes,
            "master_url": master_url,
            "new_node": new_node,
            "install_cmd": install_cmd,
            "local_country": local_country,
            "flash_ok": flash_ok,
            "flash_err": flash_err,
        },
    )


@app.post("/nodes/local-country")
def nodes_set_local_country(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    country: str = Form(...),
):
    country = country.strip()
    if country:
        (DATA_DIR / "local-country.txt").write_text(country + "\n")
    node = db.query(Node).filter(Node.role == "local").first()
    if node and country:
        node.country = country
        node.region = country
        db.commit()
    return RedirectResponse("/nodes", status_code=303)


@app.post("/nodes/generate-agent")
def nodes_generate_agent(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    name: str = Form(...),
    country: str = Form(...),
    domain: str = Form(...),
):
    domain = domain.strip().lower()
    if not domain or domain.endswith(".local"):
        return RedirectResponse(
            "/nodes?err=" + quote("Укажите DNS домен VPN (A/AAAA на IP ноды)"),
            status_code=303,
        )
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or secrets.token_hex(4)
    if db.query(Node).filter(Node.slug == slug).first():
        slug = f"{slug}-{secrets.token_hex(3)}"
    token = secrets.token_hex(24)
    node = Node(
        name=name.strip(),
        slug=slug,
        domain=domain,
        region=country.strip(),
        country=country.strip(),
        public_ip="",
        role="remote",
        api_base=None,
        api_token=token,
        agent_status="pending",
        is_active=False,
    )
    db.add(node)
    db.commit()
    db.refresh(node)
    return RedirectResponse(f"/nodes?created={node.id}", status_code=303)


@app.post("/nodes/{node_id}/domain")
def nodes_set_domain(
    node_id: int,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    domain: str = Form(...),
):
    node = db.get(Node, node_id)
    if not node or node.role != "remote":
        return RedirectResponse("/nodes?err=" + quote("Нода не найдена"), status_code=303)
    domain = domain.strip().lower()
    if not domain or domain.endswith(".local"):
        return RedirectResponse(
            "/nodes?err=" + quote("Некорректный DNS домен"),
            status_code=303,
        )
    node.domain = domain
    db.commit()
    return RedirectResponse("/nodes?msg=" + quote(f"DNS ноды «{node.name}»: {domain}"), status_code=303)


@app.post("/nodes/{node_id}/delete")
async def nodes_delete(
    node_id: int,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
):
    node = db.get(Node, node_id)
    if not node:
        raise HTTPException(404)
    if node.role == "local":
        return RedirectResponse(
            "/nodes?err=" + quote("Нельзя удалить master-ноду"),
            status_code=303,
        )
    name = node.name
    token = node.api_token
    remote_fail: list[str] = []
    users = db.query(ProxyUser).filter(ProxyUser.node_id == node_id).all()
    for pu in users:
        if remote_uses_job_queue(node) and token:
            job = create_delete_job(db, node_id=node.id, username=pu.username)
            try:
                done = await wait_for_job(job.id, timeout_sec=90.0)
                if done.status == "failed":
                    remote_fail.append(pu.username)
            except TimeoutError:
                remote_fail.append(pu.username)
        elif node.api_base and token:
            result = await delete_remote_client(node.api_base, token, pu.username)
            if not result.ok:
                remote_fail.append(pu.username)
        db.delete(pu)
    uninstall_sent = False
    if remote_uses_job_queue(node) and token:
        job = create_uninstall_node_job(db, node_id=node.id)
        uninstall_sent = True
        try:
            await wait_for_job(job.id, timeout_sec=45.0)
        except TimeoutError:
            pass
    db.query(AgentJob).filter(AgentJob.node_id == node_id).delete()
    db.delete(node)
    db.commit()
    msg = f"Нода «{name}» удалена из панели"
    if uninstall_sent:
        msg += " · команда снятия agent отправлена (vless-panel на VPS остановится)"
    if remote_fail:
        msg += f" (конфиги на agent не сняты: {', '.join(remote_fail[:5])})"
    return RedirectResponse("/nodes?msg=" + quote(msg), status_code=303)


@app.get("/nodes/{node_id}/install.sh")
def download_agent_script(
    node_id: int,
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    node = db.get(Node, node_id)
    if not node or not node.api_token:
        raise HTTPException(404)
    master = get_master_public_url(request)
    body = render_agent_install_script(
        master_url=master,
        node_token=node.api_token,
        node_name=node.name,
    )
    return Response(
        content=body,
        media_type="application/x-sh",
        headers={
            "Content-Disposition": f'attachment; filename="vless-agent-{node.slug}.sh"'
        },
    )


@app.get("/proxy", response_class=HTMLResponse)
def proxy_list(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    nodes = (
        db.query(Node)
        .filter(Node.is_active.is_(True), Node.agent_status == "online")
        .order_by(Node.country, Node.name)
        .all()
    )
    if not nodes:
        nodes = db.query(Node).filter(Node.is_active.is_(True)).order_by(Node.name).all()
    form_nodes = [n for n in nodes if n.role == "local"]
    remote_nodes = [n for n in nodes if n.role != "local"]
    from sqlalchemy.orm import joinedload

    users = (
        db.query(ProxyUser)
        .options(joinedload(ProxyUser.node))
        .order_by(ProxyUser.created_at.desc())
        .limit(100)
        .all()
    )
    flash_ok = request.query_params.get("msg")
    flash_err = request.query_params.get("err")
    if is_agent_panel():
        master = get_master_public_url(request)
        return templates.TemplateResponse(
            "proxy.html",
            {
                "request": request,
                "title": APP_TITLE,
                "admin": admin,
                "nodes": [],
                "form_nodes": [],
                "remote_nodes": [],
                "users": [],
                "error": flash_err,
                "flash_ok": flash_ok or request.query_params.get("msg"),
                "is_agent": True,
                "master_proxy_url": f"{master.rstrip('/')}/proxy",
                "local_clients": list_grouped_local_clients(),
            },
        )
    return templates.TemplateResponse(
        "proxy.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "nodes": nodes,
            "form_nodes": form_nodes,
            "remote_nodes": remote_nodes,
            "users": users,
            "error": flash_err,
            "flash_ok": flash_ok or request.query_params.get("msg"),
            "is_agent": False,
            "local_clients": list_grouped_local_clients(),
        },
    )


@app.post("/proxy")
async def proxy_create(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    node_id: int = Form(...),
    username: str = Form(...),
):
    if is_agent_panel():
        master = get_master_public_url(request)
        return templates.TemplateResponse(
            "proxy.html",
            {
                "request": request,
                "title": APP_TITLE,
                "admin": admin,
                "nodes": [],
                "form_nodes": [],
                "remote_nodes": [],
                "users": [],
                "error": f"На agent-ноде клиентов не создают. Откройте master: {master}/proxy",
                "is_agent": True,
                "master_proxy_url": f"{master.rstrip('/')}/proxy",
                "local_clients": list_grouped_local_clients(),
            },
            status_code=400,
        )
    node = db.get(Node, node_id)
    if not node or not node.is_active:
        raise HTTPException(400, "Нода недоступна — дождитесь online или выберите master")

    uname = username.strip()
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$", uname):
        raise HTTPException(400, "Недопустимое имя пользователя")
    dup = (
        db.query(ProxyUser)
        .filter(ProxyUser.node_id == node.id, ProxyUser.username == uname)
        .first()
    )

    if node.role == "local":
        result = await asyncio.to_thread(provision_local, uname)
    else:
        if not node.api_token:
            raise HTTPException(400, "Удалённая нода недоступна (нет токена)")
        if remote_uses_job_queue(node):
            job = create_provision_job(
                db,
                node_id=node.id,
                username=uname,
                has_hy2=True,
                has_wifi=True,
            )
            try:
                done = await wait_for_job(job.id, timeout_sec=180.0)
            except TimeoutError as e:
                result = ProvisionResult(False, str(e))
            else:
                if done.status == "failed":
                    result = ProvisionResult(False, done.error_message or "Ошибка на agent")
                else:
                    result = ProvisionResult(
                        ok=True,
                        message="OK",
                        hysteria_url=done.hysteria_url,
                        wifi_vless_url=done.wifi_vless_url,
                        wifi_port=done.wifi_port,
                        uuid=done.uuid,
                    )
        else:
            if not node.api_base:
                raise HTTPException(400, "Удалённая нода недоступна")
            result = await provision_remote(node.api_base, node.api_token, uname)

    if not result.ok:
        nodes = db.query(Node).filter(Node.is_active.is_(True)).all()
        users = db.query(ProxyUser).order_by(ProxyUser.created_at.desc()).limit(100).all()
        return templates.TemplateResponse(
            "proxy.html",
            {
                "request": request,
                "title": APP_TITLE,
                "admin": admin,
                "nodes": nodes,
                "form_nodes": [n for n in nodes if n.role == "local"],
                "remote_nodes": [n for n in nodes if n.role != "local"],
                "users": users,
                "error": result.message,
            },
            status_code=400,
        )

    pu = dup or ProxyUser(node_id=node.id, username=uname)
    if not dup:
        db.add(pu)
    pu.has_wifi = bool(result.wifi_vless_url)
    pu.has_mobile = False
    pu.has_hy2 = bool(result.hysteria_url)
    pu.wifi_vless_url = result.wifi_vless_url
    pu.mobile_vless_url = None
    pu.hysteria_url = result.hysteria_url
    pu.cf_vless_url = None
    pu.wifi_port = result.wifi_port
    pu.uuid = result.uuid or uname
    pu.exit_country = node.country or node.region or ""
    pu.exit_ip = node_vpn_host(node) or node.public_ip or ""
    db.commit()
    db.refresh(pu)
    ensure_qr_codes_for_user(
        uname,
        hysteria_url=result.hysteria_url,
        wifi_vless_url=result.wifi_vless_url,
    )
    return RedirectResponse(f"/proxy/{pu.id}", status_code=303)


@app.post("/proxy/sync-from-agents")
async def proxy_sync_from_agents(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
):
    if is_agent_panel():
        return RedirectResponse("/proxy?err=Только на master", status_code=303)
    nodes = (
        db.query(Node)
        .filter(Node.role == "remote", Node.is_active.is_(True), Node.api_token.isnot(None))
        .all()
    )
    if not nodes:
        return RedirectResponse("/proxy?err=Нет online agent-нод", status_code=303)
    synced_nodes: list[str] = []
    errors: list[str] = []
    for node in nodes:
        if not remote_uses_job_queue(node):
            continue
        job = create_import_all_job(db, node_id=node.id)
        try:
            done = await wait_for_job(job.id, timeout_sec=120.0)
        except TimeoutError:
            errors.append(node.name)
            continue
        if done.status != "done":
            errors.append(node.name)
            continue
        synced_nodes.append(node.name)
    msg = "Синхронизация с agent-нодами выполнена"
    if synced_nodes:
        msg += ": " + ", ".join(synced_nodes)
    if errors:
        msg += f" (не ответили: {', '.join(errors)})"
    return RedirectResponse("/proxy?msg=" + quote(msg), status_code=303)


@app.get("/proxy/local/{username}", response_class=HTMLResponse)
def agent_proxy_local_view(
    username: str,
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
):
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$", username):
        raise HTTPException(400)
    urls = load_local_client_urls(username)
    if not urls:
        raise HTTPException(404, "Конфиг не найден на ноде")
    hy2 = urls.get("hysteria_url")
    pc_url = urls.get("wifi_vless_url")
    mobile_url = urls.get("mobile_vless_url")
    grpc_url = urls.get("grpc_vless_url")
    master = get_master_public_url(request)
    return templates.TemplateResponse(
        "agent_proxy_local.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "username": username,
            "hysteria_url": hy2,
            "wifi_vless_url": pc_url,
            "mobile_vless_url": mobile_url,
            "grpc_vless_url": grpc_url,
            "master_proxy_url": f"{master.rstrip('/')}/proxy",
            "flash_err": request.query_params.get("err"),
        },
    )


@app.post("/proxy/local/{username}/delete")
async def agent_proxy_local_delete(
    username: str,
    admin: AdminUser = Depends(get_current_admin),
    _: None = Depends(require_form_csrf),
):
    if not is_agent_panel():
        raise HTTPException(404)
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}$", username):
        raise HTTPException(400)
    urls = load_local_client_urls(username)
    has_hy2 = bool(urls.get("hysteria_url") or urls.get("wifi_vless_url"))
    result = await asyncio.to_thread(delete_local, username) if has_hy2 else \
        ProvisionResult(False, "Конфиг Hysteria2 не найден на ноде")
    if not result.ok:
        return RedirectResponse(
            f"/proxy/local/{username}?err={quote(result.message[:180])}",
            status_code=303,
        )
    ok_m, msg_m = await master_unregister_proxy_user(username)
    flash = "Удалено на ноде"
    if ok_m:
        flash += " и в master"
    else:
        flash += f"; master: {msg_m[:120]}"
    return RedirectResponse(f"/proxy?msg={quote(flash)}", status_code=303)


@app.get("/proxy/{user_id}", response_class=HTMLResponse)
def proxy_detail(
    user_id: int,
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    pu = db.get(ProxyUser, user_id)
    if not pu:
        raise HTTPException(404)
    node = db.get(Node, pu.node_id)

    # Локальная нода: показываем актуальный конфиг с диска, а не закешированный в БД.
    # Правки vless_manager.sh (например, смена хоста на прямой IP) не должны оставлять
    # устаревшую ссылку в вебе.
    if node and node.role == "local":
        local_urls = load_local_client_urls(pu.username)
        changed = False
        hy2 = local_urls.get("hysteria_url")
        if hy2 and hy2 != pu.hysteria_url:
            pu.hysteria_url = hy2
            changed = True
        pc_url = local_urls.get("wifi_vless_url")
        if pc_url and pc_url != pu.wifi_vless_url:
            pu.wifi_vless_url = pc_url
            pu.wifi_port = _extract_port_from_vless(pc_url)
            pu.uuid = _extract_uuid_from_vless(pc_url) or pu.uuid
            pu.has_wifi = True
            changed = True
        if changed:
            db.commit()

    ensure_qr_codes_for_user(
        pu.username,
        hysteria_url=pu.hysteria_url,
        wifi_vless_url=pu.wifi_vless_url,
    )
    qr_hy2 = qr_png_path(pu.username)
    qr_pc = qr_png_path(pu.username, "pc")
    flash_err = request.query_params.get("err")
    flash_ok = request.query_params.get("msg")
    return templates.TemplateResponse(
        "proxy_detail.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "user": pu,
            "node": node,
            "qr_hy2": qr_hy2.name if qr_hy2 else None,
            "qr_pc": qr_pc.name if qr_pc else None,
            "flash_err": flash_err,
            "flash_ok": flash_ok,
        },
    )


@app.post("/proxy/{user_id}/generate-pc")
async def proxy_generate_pc(
    user_id: int,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
):
    pu = db.get(ProxyUser, user_id)
    if not pu:
        raise HTTPException(404)
    node = db.get(Node, pu.node_id)
    if not node:
        raise HTTPException(400, "Нода не найдена")

    if node.role == "local":
        result = await asyncio.to_thread(provision_pc_local, pu.username)
    else:
        if not node.api_token:
            raise HTTPException(400, "Удалённая нода недоступна (нет токена)")
        if remote_uses_job_queue(node):
            job = create_provision_job(
                db,
                node_id=node.id,
                username=pu.username,
                has_hy2=True,
                has_wifi=True,
            )
            try:
                done = await wait_for_job(job.id, timeout_sec=180.0)
            except TimeoutError as e:
                result = ProvisionResult(False, str(e))
            else:
                if done.status == "failed":
                    result = ProvisionResult(False, done.error_message or "Ошибка на agent")
                else:
                    result = ProvisionResult(
                        ok=True,
                        message="OK",
                        hysteria_url=done.hysteria_url,
                        wifi_vless_url=done.wifi_vless_url,
                        wifi_port=done.wifi_port,
                        uuid=done.uuid,
                    )
        else:
            if not node.api_base:
                raise HTTPException(400, "Удалённая нода недоступна")
            result = await provision_remote(node.api_base, node.api_token, pu.username)

    if not result.ok:
        return RedirectResponse(
            f"/proxy/{user_id}?err={quote(result.message[:180])}",
            status_code=303,
        )

    if result.wifi_vless_url:
        pu.wifi_vless_url = result.wifi_vless_url
        pu.wifi_port = result.wifi_port
        pu.has_wifi = True
        pu.uuid = result.uuid or pu.uuid
        db.commit()
        ensure_qr_codes_for_user(
            pu.username,
            hysteria_url=pu.hysteria_url,
            wifi_vless_url=pu.wifi_vless_url,
        )
    return RedirectResponse(f"/proxy/{user_id}?msg=PC VLESS сгенерирован", status_code=303)


@app.post("/proxy/{user_id}/delete")
async def proxy_delete(
    user_id: int,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
):
    pu = db.get(ProxyUser, user_id)
    if not pu:
        raise HTTPException(404)
    node = db.get(Node, pu.node_id)
    if not node:
        raise HTTPException(400, "Нода не найдена")

    if node.role == "local":
        result = await asyncio.to_thread(delete_local, pu.username)
    else:
        if not node.api_token:
            raise HTTPException(400, "Удалённая нода недоступна")
        if remote_uses_job_queue(node):
            job = create_delete_job(
                db,
                node_id=node.id,
                username=pu.username,
                has_hy2=True,
                has_wifi=True,
            )
            try:
                job = await wait_for_job(job.id)
            except TimeoutError as e:
                result = ProvisionResult(False, str(e))
            else:
                if job.status == "failed":
                    result = ProvisionResult(False, job.error_message or "Ошибка на agent")
                else:
                    result = ProvisionResult(True, "Конфиг удалён на удалённой ноде")
        else:
            if not node.api_base:
                raise HTTPException(400, "Удалённая нода недоступна")
            result = await delete_remote_client(node.api_base, node.api_token, pu.username)

    if not result.ok:
        return RedirectResponse(
            f"/proxy/{user_id}?err={quote(result.message[:180])}",
            status_code=303,
        )
    db.delete(pu)
    db.commit()
    return RedirectResponse("/proxy?msg=Клиент удалён", status_code=303)


@app.get("/qr/{filename}")
def serve_qr(filename: str, admin: AdminUser = Depends(get_current_admin)):
    if not re.match(r"^[a-zA-Z0-9._-]+\.png$", filename):
        raise HTTPException(400)
    path = QR_DIR / filename
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png")


@app.get("/certs", response_class=HTMLResponse)
def certs_page(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    msg: str | None = None,
    err: str | None = None,
):
    data = all_cert_status()
    settings = get_settings(db)
    tls = {}
    tls_env = VLESS_CONFIG_DIR / "tls.env"
    if tls_env.is_file():
        for line in tls_env.read_text().splitlines():
            if line.startswith("PUBLIC_HOST="):
                tls["public_host"] = line.split("=", 1)[1].strip()
            if line.startswith("LE_EMAIL="):
                tls["email"] = line.split("=", 1)[1].strip()
    return templates.TemplateResponse(
        "certs.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "data": data,
            "settings": settings,
            "tls": tls,
            "flash_ok": msg,
            "flash_err": err,
        },
    )


@app.post("/certs/renew")
async def certs_renew(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    cert_name: str = Form(""),
):
    result = await asyncio.to_thread(renew_certificates, cert_name.strip() or None)
    from app.services.notify import notify_admin

    settings = get_settings(db)
    await notify_admin(settings, "Сертификат: renew", result.message)
    if result.ok:
        return RedirectResponse(f"/certs?msg={quote(result.message[:200])}", status_code=303)
    return RedirectResponse(f"/certs?err={quote(result.message[:200])}", status_code=303)


@app.post("/certs/reissue")
async def certs_reissue(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    domain: str = Form(...),
    email: str = Form(""),
):
    result = await asyncio.to_thread(reissue_new_domain, domain, email.strip() or None)
    from app.services.notify import notify_admin

    settings = get_settings(db)
    await notify_admin(settings, "Сертификат: новый DNS", result.message)
    if result.ok:
        return RedirectResponse(f"/certs?msg={quote(result.message[:200])}", status_code=303)
    return RedirectResponse(f"/certs?err={quote(result.message[:200])}", status_code=303)


@app.post("/certs/sync-hysteria")
async def certs_sync_hysteria(
    admin: AdminUser = Depends(get_current_admin),
    _: None = Depends(require_form_csrf),
):
    result = await asyncio.to_thread(sync_hysteria_from_le)
    if result.ok:
        return RedirectResponse(f"/certs?msg={result.message}", status_code=303)
    return RedirectResponse(f"/certs?err={result.message[:200]}", status_code=303)


@app.post("/certs/settings")
def certs_settings(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    auto_renew: str | None = Form(None),
    auto_renew_days: int = Form(3),
):
    settings = get_settings(db)
    settings.auto_renew_enabled = auto_renew == "on"
    settings.auto_renew_days = max(1, min(30, auto_renew_days))
    db.commit()
    return RedirectResponse("/certs?msg=Настройки автопродления сохранены", status_code=303)


# --- Cloudflare (обход блокировок через CDN) ---


@app.get("/cloudflare", response_class=HTMLResponse)
async def cloudflare_page(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    msg: str | None = None,
    err: str | None = None,
):
    settings = get_settings(db)
    local = db.query(Node).filter(Node.role == "local").first()
    server = await asyncio.to_thread(cf_server_status)

    zone_info: dict | None = None
    ssl_mode: str | None = None
    name_servers: list[str] = []
    if settings.cf_api_token and settings.cf_zone:
        zres = await get_zone(settings.cf_api_token, settings.cf_zone)
        if zres.ok and zres.data:
            zone_info = {
                "id": zres.data.get("id"),
                "name": zres.data.get("name"),
                "status": zres.data.get("status"),
            }
            name_servers = zres.data.get("name_servers") or []
            sres = await get_ssl_mode(settings.cf_api_token, zone_info["id"])
            if sres.ok and isinstance(sres.data, dict):
                ssl_mode = sres.data.get("value")

    return templates.TemplateResponse(
        "cloudflare.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "settings": settings,
            "server": server,
            "local_ip": (local.public_ip if local else "") or "",
            "zone_info": zone_info,
            "ssl_mode": ssl_mode,
            "name_servers": name_servers,
            "origin_check": None,
            "flash_ok": msg,
            "flash_err": err,
        },
    )


@app.post("/cloudflare/settings")
async def cloudflare_settings(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    cf_enabled: str | None = Form(None),
    cf_api_token: str = Form(""),
    cf_zone: str = Form(""),
    cf_hostname: str = Form(""),
    cf_path: str = Form("/ws-akuma67"),
    cf_port: int = Form(8443),
    cf_ssl_mode: str = Form("full"),
):
    settings = get_settings(db)
    settings.cf_enabled = cf_enabled == "on"
    if cf_api_token.strip():
        settings.cf_api_token = cf_api_token.strip()
    settings.cf_zone = cf_zone.strip().lower().rstrip(".")
    settings.cf_hostname = normalize_hostname(cf_hostname, settings.cf_zone)
    p = cf_path.strip()
    settings.cf_path = p if p.startswith("/") else "/" + p
    settings.cf_port = max(1, min(65535, int(cf_port or 8443)))
    sec = cf_ssl_mode.strip().lower()
    settings.cf_ssl_mode = sec if sec in ("off", "flexible", "full", "strict", "full(strict)") else "full"
    db.commit()

    write_cf_env(
        host=settings.cf_hostname or "",
        path=settings.cf_path,
        port=settings.cf_port,
        zone=settings.cf_zone,
    )
    ok, out = await asyncio.to_thread(ensure_cf_server)
    if settings.cf_enabled and not ok:
        return RedirectResponse(
            f"/cloudflare?err={quote('xray-cf не поднялся: ' + out[:120])}",
            status_code=303,
        )
    return RedirectResponse("/cloudflare?msg=Настройки Cloudflare сохранены", status_code=303)


@app.post("/cloudflare/setup")
async def cloudflare_setup(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
):
    settings = get_settings(db)
    token = settings.cf_api_token.strip()
    zone_name = settings.cf_zone
    if not token:
        return RedirectResponse("/cloudflare?err=Сначала сохраните API-токен Cloudflare", status_code=303)
    if not zone_name:
        return RedirectResponse("/cloudflare?err=Укажите зону (домен) в Cloudflare", status_code=303)

    zres = await get_zone(token, zone_name)
    if not zres.ok:
        return RedirectResponse(f"/cloudflare?err={quote(zres.message[:180])}", status_code=303)
    zone_id = zres.data["id"]

    hostname = settings.cf_hostname or normalize_hostname("vpn", zone_name)
    if not hostname:
        return RedirectResponse("/cloudflare?err=Не определён hostname для VPN", status_code=303)

    local = db.query(Node).filter(Node.role == "local").first()
    origin_ip = (local.public_ip if local else "").strip()
    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", origin_ip):
        origin_ip = await asyncio.to_thread(detect_egress_public_ip)
    if not re.match(r"^\d+\.\d+\.\d+\.\d+$", origin_ip):
        return RedirectResponse("/cloudflare?err=Не удалось определить IPv4 сервера", status_code=303)

    d = await ensure_dns_record(token, zone_id, hostname, origin_ip, proxied=True)
    if not d.ok:
        return RedirectResponse(f"/cloudflare?err={quote(d.message[:180])}", status_code=303)

    o = await ensure_origin_rule(token, zone_id, hostname, settings.cf_port)
    if not o.ok:
        return RedirectResponse(f"/cloudflare?err={quote(o.message[:180])}", status_code=303)

    s = await set_ssl_mode(token, zone_id, settings.cf_ssl_mode or "full")
    if not s.ok:
        return RedirectResponse(f"/cloudflare?err={quote(s.message[:180])}", status_code=303)

    settings.cf_hostname = hostname
    settings.cf_zone = zone_name
    db.commit()
    write_cf_env(
        host=hostname,
        path=settings.cf_path,
        port=settings.cf_port,
        zone=zone_name,
    )
    await asyncio.to_thread(ensure_cf_server)
    msg = (
        f"Готово: DNS {hostname}→{origin_ip} (proxied), Origin Rule → :{settings.cf_port}, "
        f"SSL={settings.cf_ssl_mode}. Не забудьте перенести NS у регистратора, если ещё не сделали."
    )
    return RedirectResponse("/cloudflare?msg=" + quote(msg), status_code=303)


@app.post("/cloudflare/check")
async def cloudflare_check(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
):
    settings = get_settings(db)
    if not settings.cf_hostname:
        return RedirectResponse("/cloudflare?err=Укажите hostname (например vpn.домен)", status_code=303)
    res = await check_origin(settings.cf_hostname, settings.cf_path)
    if res.ok:
        return RedirectResponse(f"/cloudflare?msg={quote(res.message)}", status_code=303)
    return RedirectResponse(f"/cloudflare?err={quote(res.message)}", status_code=303)


@app.get("/profile", response_class=HTMLResponse)
def profile_page(
    request: Request,
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    msg: str | None = None,
    err: str | None = None,
):
    settings = get_settings(db)
    return templates.TemplateResponse(
        "profile.html",
        {
            "request": request,
            "title": APP_TITLE,
            "admin": admin,
            "settings": settings,
            "flash_ok": msg,
            "flash_err": err,
        },
    )


@app.post("/profile/password")
def profile_password(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    current_password: str = Form(...),
    new_password: str = Form(...),
    new_password2: str = Form(...),
):
    if not verify_password(current_password, admin.password_hash):
        return RedirectResponse("/profile?err=Неверный текущий пароль", status_code=303)
    if len(new_password) < 6 or not validate_password_length(new_password):
        return RedirectResponse("/profile?err=Новый пароль ≥ 6 символов", status_code=303)
    if new_password != new_password2:
        return RedirectResponse("/profile?err=Пароли не совпадают", status_code=303)
    admin.password_hash = hash_password(new_password)
    db.commit()
    return RedirectResponse("/profile?msg=Пароль изменён", status_code=303)


@app.post("/profile/notifications")
def profile_notifications(
    admin: AdminUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    _: None = Depends(require_form_csrf),
    telegram_bot_token: str = Form(""),
    telegram_chat_id: str = Form(""),
    notify_email: str = Form(""),
    notify_on_cert: str | None = Form(None),
    smtp_host: str = Form(""),
    smtp_port: int = Form(587),
    smtp_user: str = Form(""),
    smtp_password: str = Form(""),
    smtp_security: str = Form("starttls"),
    smtp_from_email: str = Form(""),
):
    settings = get_settings(db)
    settings.telegram_bot_token = telegram_bot_token.strip()
    settings.telegram_chat_id = telegram_chat_id.strip()
    settings.notify_email = notify_email.strip()
    settings.notify_on_cert = notify_on_cert == "on"
    settings.smtp_host = smtp_host.strip()
    settings.smtp_port = max(1, min(65535, int(smtp_port or 587)))
    settings.smtp_user = smtp_user.strip()
    if smtp_password.strip():
        settings.smtp_password = smtp_password.strip()
    sec = smtp_security.strip().lower()
    settings.smtp_security = sec if sec in ("none", "starttls", "ssl") else "starttls"
    settings.smtp_from_email = smtp_from_email.strip()
    db.commit()
    return RedirectResponse("/profile?msg=Оповещения сохранены", status_code=303)


# --- Agent API ---


@app.get("/api/v1/health")
def api_health():
    return {"ok": True, "service": "astra-gateway"}


def _authorize_agent_api(request: Request, db: Session) -> None:
    import os

    auth = request.headers.get("Authorization")
    token = ""
    if auth and auth.startswith("Bearer "):
        token = auth.removeprefix("Bearer ").strip()
    expected = os.environ.get("VLESS_PANEL_AGENT_TOKEN", "").strip()
    if expected and token and secrets.compare_digest(token, expected):
        return
    if token and _node_by_agent_token(db, token):
        return
    raise HTTPException(403, "Invalid agent token")


@app.get("/api/v1/ports")
def api_ports(request: Request, db: Session = Depends(get_db)):
    _authorize_agent_api(request, db)
    return port_status()


@app.get("/api/v1/username-available")
def api_username_available(
    request: Request,
    db: Session = Depends(get_db),
    username: str = "",
    wifi: str = "true",
    mobile: str = "true",
):
    _authorize_agent_api(request, db)
    from app.services.name_check import validate_new_username

    do_wifi = wifi.lower() in ("1", "true", "yes", "on")
    do_mobile = mobile.lower() in ("1", "true", "yes", "on")
    ok, reason = validate_new_username(username.strip(), wifi=do_wifi, mobile=do_mobile)
    if ok:
        return {"available": True}
    return {"available": False, "reason": reason}


@app.get("/api/v1/agent/install.sh")
def api_agent_install_sh(token: str, request: Request, db: Session = Depends(get_db)):
    node = _node_by_agent_token(db, token)
    if not node:
        raise HTTPException(404, "Invalid token")
    master = get_master_public_url(request)
    return Response(
        content=render_agent_install_script(
            master_url=master,
            node_token=token,
            node_name=node.name,
        ),
        media_type="text/plain; charset=utf-8",
    )


def _bundle_paths() -> list[tuple[str, Path]]:
    panel_src = REPO_PANEL
    if not (panel_src / "install_panel.sh").is_file():
        panel_src = Path("/opt/vless-manager/panel")
    mgr = REPO_ROOT / "vless_manager.sh"
    if not mgr.is_file():
        mgr = Path("/opt/vless-manager/vless_manager.sh")
    items: list[tuple[str, Path]] = []
    if panel_src.is_dir():
        for p in panel_src.rglob("*"):
            if p.is_file() and "venv" not in p.parts and "__pycache__" not in p.parts:
                items.append((f"panel/{p.relative_to(panel_src)}", p))
    if mgr.is_file():
        items.append(("vless_manager.sh", mgr))
    inst = REPO_ROOT / "install_vless_manager.sh"
    if not inst.is_file():
        inst = Path("/opt/vless-manager/install_vless_manager.sh")
    if inst.is_file():
        items.append(("install_vless_manager.sh", inst))
    vss = REPO_ROOT / "vless-servers-script.sh"
    if vss.is_file():
        items.append(("vless-servers-script.sh", vss))
    return items


@app.get("/api/v1/agent/auth-check")
def api_agent_auth_check(request: Request, db: Session = Depends(get_db)):
    """Проверка Bearer-токена ноды без постановки задач в processing."""
    node = _agent_node_from_request(request, db)
    if not node:
        raise HTTPException(403, "Invalid agent token")
    return Response(status_code=204)


@app.get("/api/v1/agent/next-job")
def api_agent_next_job(request: Request, db: Session = Depends(get_db)):
    node = _agent_node_from_request(request, db)
    if not node:
        raise HTTPException(403, "Invalid agent token")
    reclaim_stale_jobs(db)
    job = (
        db.query(AgentJob)
        .filter(AgentJob.node_id == node.id, AgentJob.status == "pending")
        .order_by(AgentJob.id.asc())
        .first()
    )
    if not job:
        return Response(status_code=204)
    job.status = "processing"
    job.updated_at = datetime.utcnow()
    node.last_seen = datetime.utcnow()
    if node.agent_status != "online":
        node.agent_status = "online"
    db.commit()
    return {
        "id": job.id,
        "job_type": job.job_type,
        "username": job.username,
        "has_wifi": job.has_wifi,
        "has_mobile": job.has_mobile,
        "has_hy2": job.has_hy2,
    }


@app.post("/api/v1/agent/unregister-proxy-user")
async def api_agent_unregister_proxy_user(
    request: Request, db: Session = Depends(get_db)
):
    node = _agent_node_from_request(request, db)
    if not node:
        raise HTTPException(403, "Invalid agent token")
    body = await request.json()
    username = (body.get("username") or "").strip()
    if not username:
        raise HTTPException(400, "username required")
    pu = (
        db.query(ProxyUser)
        .filter(ProxyUser.node_id == node.id, ProxyUser.username == username)
        .first()
    )
    if pu:
        db.delete(pu)
        db.commit()
    return {"ok": True, "removed": bool(pu)}


@app.post("/api/v1/agent/job-result")
async def api_agent_job_result(request: Request, db: Session = Depends(get_db)):
    node = _agent_node_from_request(request, db)
    if not node:
        raise HTTPException(403, "Invalid agent token")
    body = await request.json()
    job_id = body.get("job_id")
    job = db.get(AgentJob, job_id)
    if not job or job.node_id != node.id:
        raise HTTPException(404, "Job not found")
    if body.get("ok"):
        job.status = "done"
        job.error_message = None
        job.wifi_vless_url = body.get("wifi_vless_url")
        job.mobile_vless_url = body.get("mobile_vless_url")
        job.hysteria_url = body.get("hysteria_url")
        job.cf_vless_url = body.get("cf_vless_url")
        job.wifi_port = body.get("wifi_port")
        job.uuid = body.get("uuid")
        imported = body.get("imported_clients")
        if isinstance(imported, list) and imported:
            apply_imported_clients(db, node, imported)
    else:
        job.status = "failed"
        job.error_message = (body.get("error_message") or "failed")[:4000]
    job.updated_at = datetime.utcnow()
    node.last_seen = datetime.utcnow()
    db.commit()
    return {"ok": True}


@app.get("/api/v1/agent/admin-sync")
def api_agent_admin_sync(token: str, db: Session = Depends(get_db)):
    node = _node_by_agent_token(db, token)
    if not node:
        raise HTTPException(403, "Invalid token")
    admin = db.query(AdminUser).order_by(AdminUser.id.asc()).first()
    if not admin:
        raise HTTPException(503, "Admin user not configured on master")
    return {"username": admin.username, "password_hash": admin.password_hash}


@app.get("/api/v1/agent/bundle.tar.gz")
def api_agent_bundle(token: str, db: Session = Depends(get_db)):
    node = _node_by_agent_token(db, token)
    if not node:
        raise HTTPException(403, "Invalid token")
    items = _bundle_paths()
    if not items:
        raise HTTPException(500, "Bundle sources not found on master")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for arcname, path in items:
            tar.add(path, arcname=arcname)
    buf.seek(0)
    return Response(content=buf.getvalue(), media_type="application/gzip")


@app.post("/api/v1/nodes/register")
async def api_nodes_register(request: Request, db: Session = Depends(get_db)):
    body = await request.json()
    token = (body.get("token") or "").strip()
    node = _node_by_agent_token(db, token)
    if not node:
        raise HTTPException(404, "Unknown token")
    apply_agent_public_ip(node, (body.get("public_ip") or "").strip())
    incoming_domain = (body.get("domain") or "").strip()
    if incoming_domain:
        placeholder = f"{node.slug}.local"
        if not node.domain or node.domain.endswith(".local") or node.domain == placeholder:
            node.domain = incoming_domain
    if body.get("country") and not node.country:
        node.country = body["country"].strip()
    api_base = (body.get("api_base") or "").strip()
    if api_base:
        node.api_base = api_base.rstrip("/")
    elif node.public_ip:
        node.api_base = f"http://{node.public_ip}:8765"
    node.agent_status = "online"
    node.is_active = True
    node.last_seen = datetime.utcnow()
    db.commit()
    return {
        "ok": True,
        "node_id": node.id,
        "name": node.name,
        "vpn_domain": node.domain,
    }


@app.post("/api/v1/agent/heartbeat")
async def api_agent_heartbeat(request: Request, db: Session = Depends(get_db)):
    node = _agent_node_from_request(request, db)
    if not node:
        raise HTTPException(403, "Invalid agent token")
    body = await request.json()
    apply_agent_public_ip(node, (body.get("public_ip") or "").strip())
    apply_node_metrics(node, body)
    node.last_seen = datetime.utcnow()
    if node.agent_status != "online":
        node.agent_status = "online"
    db.commit()
    return {"ok": True, "public_ip": node.public_ip}


@app.get("/api/v1/agent/node-config")
def api_agent_node_config(request: Request, db: Session = Depends(get_db)):
    node = _agent_node_from_request(request, db)
    if not node:
        raise HTTPException(403, "Invalid agent token")
    return {
        "vpn_domain": node.domain,
        "country": node.country or node.region,
        "name": node.name,
    }


@app.post("/api/v1/nodes/install-failed")
async def api_nodes_install_failed(request: Request, db: Session = Depends(get_db)):
    body = await request.json()
    token = (body.get("token") or "").strip()
    node = _node_by_agent_token(db, token)
    if not node:
        raise HTTPException(404, "Unknown token")
    if node.agent_status == "online":
        return {"ok": True, "ignored": True, "reason": "already online"}
    node.agent_status = "error"
    node.is_active = False
    node.last_seen = datetime.utcnow()
    db.commit()
    return {"ok": True, "node_id": node.id, "agent_status": node.agent_status}


@app.post("/api/v1/delete")
async def api_delete(
    request: Request,
    db: Session = Depends(get_db),
):
    _authorize_agent_api(request, db)
    body = await request.json()
    username = body.get("username", "")
    result = delete_local(username)
    if not result.ok:
        raise HTTPException(400, result.message)
    return {"ok": True}


@app.post("/api/v1/provision")
async def api_provision(
    request: Request,
    db: Session = Depends(get_db),
):
    _authorize_agent_api(request, db)
    body = await request.json()
    username = body.get("username", "")
    result = provision_local(username)
    if not result.ok:
        raise HTTPException(400, result.message)
    return {
        "hysteria_url": result.hysteria_url,
        "wifi_vless_url": result.wifi_vless_url,
        "wifi_port": result.wifi_port,
        "uuid": result.uuid,
    }


@app.get("/", include_in_schema=False)
def root(admin: AdminUser | None = Depends(get_optional_admin)):
    if admin:
        return RedirectResponse("/dashboard", status_code=303)
    return RedirectResponse("/login", status_code=303)
