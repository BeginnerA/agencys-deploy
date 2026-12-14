"""服务器服务日志清理 API（admin-only）

所有清理逻辑在 webapp.server_logs；本层只做参数校验、权限、错误码映射与审计。
错误体统一 {error, code, message, ...details}，前端从 message 取中文提示。
"""
from flask import Blueprint, current_app, g, jsonify, request

from .. import db as dbm
from .. import server_logs as sl
from ..auth import audit, require_auth, require_role

server_log_bp = Blueprint("server_log", __name__)

_SCOPE_FIELDS = ("project_id", "env_id", "service_id", "server_id")


def _scope_from(payload):
    return {key: payload.get(key) for key in _SCOPE_FIELDS if payload.get(key)}


def _error_response(exc):
    payload = {"error": exc.code, "code": exc.code, "message": exc.message}
    payload.update(exc.details or {})
    return jsonify(payload), exc.status


@server_log_bp.route("/logs/server-cleanup/targets")
@require_auth
@require_role("admin")
def server_cleanup_targets():
    """可选目标目录（不连接 SSH）：项目/环境/服务器/服务"""
    project_id = request.args.get("project_id", 0, type=int)
    if not project_id:
        return jsonify({"error": "缺少 project_id", "code": "bad_request",
                        "message": "缺少 project_id"}), 400
    db_path = current_app.config["DB_PATH"]
    project = dbm.get_record(db_path, "projects", project_id)
    if not project:
        return jsonify({"error": "项目不存在", "code": "not_found",
                        "message": f"项目不存在: {project_id}"}), 404
    from deploy_strategies.base import process_modes
    try:
        modes = set(process_modes())
    except Exception:
        modes = set(sl._PROCESS_MODES_FALLBACK)

    environments = []
    for env in dbm.list_environments(db_path, project_id):
        environments.append({
            "id": env["id"], "name": env["name"],
            "servers": [{"id": s["id"], "host": s["host"],
                         "ssh_port": int(s.get("ssh_port") or 22)}
                        for s in dbm.list_env_servers(db_path, env["id"])]})
    services = []
    for svc in dbm.list_services(db_path, project_id):
        mode = svc.get("deploy_mode") or "container"
        path_ok = False
        try:
            path_ok = bool(svc.get("clear_log_dir")) and bool(
                sl.validate_log_root(svc["clear_log_dir"]))
        except sl.ServerLogError:
            path_ok = False
        services.append({
            "id": svc["id"], "name": svc["name"], "deploy_mode": mode,
            "clear_log_dir_set": path_ok,
            "container_target": mode == "container",
            "systemd_target": mode in modes})
    return jsonify({"project": {"id": project["id"], "name": project["name"]},
                    "environments": environments, "services": services})


@server_log_bp.route("/logs/server-cleanup/settings")
@require_auth
@require_role("admin")
def get_server_cleanup_settings():
    return jsonify(sl.load_settings(current_app.config["DB_PATH"]))


@server_log_bp.route("/logs/server-cleanup/settings", methods=["PUT"])
@require_auth
@require_role("admin")
def put_server_cleanup_settings():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "invalid_settings", "code": "invalid_settings",
                        "message": "设置必须是 JSON 对象"}), 400
    try:
        settings = sl.save_settings(current_app.config["DB_PATH"], body)
    except sl.ServerLogError as exc:
        return _error_response(exc)
    audit("update_server_log_settings", "server_logs", 0,
          {"settings": sorted(body.keys())})
    return jsonify(settings)


@server_log_bp.route("/logs/server-cleanup/scan", methods=["POST"])
@require_auth
@require_role("admin")
def server_cleanup_scan():
    """dry-run 预览：只读扫描，不产生任何变更"""
    body = request.get_json(silent=True) or {}
    options = body.get("options") if isinstance(body.get("options"), dict) else None
    try:
        preview = sl.scan(
            current_app.config["DB_PATH"], _scope_from(body), options=options,
            user_id=g.user["id"], username=g.user["username"], via="web")
    except sl.ServerLogError as exc:
        return _error_response(exc)
    except Exception:
        current_app.logger.exception("[server-logs] 扫描失败")
        return jsonify({"error": "internal_error", "code": "internal_error",
                        "message": "扫描失败，请查看平台日志"}), 500
    return jsonify(preview)


@server_log_bp.route("/logs/server-cleanup/run", methods=["POST"])
@require_auth
@require_role("admin")
def server_cleanup_run():
    """执行清理；dry_run 缺省为 true，只重新扫描返回预览"""
    body = request.get_json(silent=True) or {}
    options = body.get("options") if isinstance(body.get("options"), dict) else None
    db_path = current_app.config["DB_PATH"]
    scope = _scope_from(body)
    if body.get("dry_run", True):
        try:
            preview = sl.scan(db_path, scope, options=options,
                              user_id=g.user["id"],
                              username=g.user["username"], via="web")
        except sl.ServerLogError as exc:
            return _error_response(exc)
        return jsonify(preview)
    try:
        result = sl.cleanup(
            db_path, scope, body.get("plan_hash") or "", options=options,
            confirm=bool(body.get("confirm")),
            confirm_journal_scope=bool(body.get("confirm_journal_scope")),
            user_id=g.user["id"], username=g.user["username"], via="web")
    except sl.ServerLogError as exc:
        return _error_response(exc)
    except Exception:
        current_app.logger.exception("[server-logs] 清理失败")
        return jsonify({"error": "internal_error", "code": "internal_error",
                        "message": "清理失败，请查看平台日志"}), 500
    return jsonify(result)