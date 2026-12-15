"""发布任务路由：创建/列表/详情/日志/终止"""
from flask import Blueprint, request, jsonify, current_app, g

from deploy_safety import validate_version
from .. import db as dbm
from ..auth import require_auth, require_role, audit
from ..task_manager import submit_task, tail_log, kill_task
from ..deploy_scheduler import check_deploy_window
from . import task_busy_response

deploy_bp = Blueprint("deploy", __name__)


def _json_body():
    """解析 JSON 请求体；非对象（数组/字符串/null/解析失败）返回 None"""
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else None


def _bool_field(body, key, default=False):
    """严格布尔取值：缺省用默认；非布尔返回 None 表示非法"""
    if key not in body:
        return default
    if not isinstance(body[key], bool):
        return None
    return body[key]


def _resolve_ref(db_path, project_id, type_, ref_id):
    """按类型解析引用记录；不存在或不属于该项目返回 None（越权信息隐藏）"""
    table = "services" if type_ in ("project", "restart") else "pipelines"
    rec = dbm.get_record(db_path, table, ref_id)
    if not rec or rec["project_id"] != project_id:
        return None
    return rec


@deploy_bp.route("/tasks", methods=["POST"])
@require_auth
@require_role("admin", "operator")
def create_task():
    body = _json_body()
    if body is None:
        return jsonify({"error": "请求体必须为 JSON 对象"}), 400
    project_id = body.get("project_id")
    type_ = body.get("type", "project")
    ref_id = body.get("ref_id")
    if not isinstance(project_id, int) or isinstance(project_id, bool) \
            or not isinstance(ref_id, int) or isinstance(ref_id, bool) \
            or type_ not in ("project", "pipeline", "restart"):
        return jsonify({"error": "project_id/ref_id 必填（整数），type 为 project/pipeline/restart"}), 400
    rec = _resolve_ref(current_app.config["DB_PATH"], project_id, type_, ref_id)
    if not rec:
        return jsonify({"error": "引用的服务/流水线不存在"}), 404
    for k in ("env", "version", "previous_version"):
        if not isinstance(body.get(k, ""), str):
            return jsonify({"error": f"{k} 必须为字符串"}), 400
    env = body.get("env", "")
    version = body.get("version", "")
    previous_version = body.get("previous_version", "")
    rollback = _bool_field(body, "rollback", False)
    auto_version = _bool_field(body, "auto_version", False)
    skip_build = _bool_field(body, "skip_build", False)
    no_git_tag = _bool_field(body, "no_git_tag", False)
    force_window = _bool_field(body, "force_window", False)
    canary = _bool_field(body, "canary", False)
    # 结束维护并重启（WAR 维护态专用）：必须显式传布尔 true，绝不默认开启
    release_maintenance = _bool_field(body, "release_maintenance", False)
    if rollback is None or auto_version is None or skip_build is None or force_window is None or no_git_tag is None or canary is None or release_maintenance is None:
        return jsonify({"error": "rollback/auto_version/skip_build/no_git_tag/force_window/canary/release_maintenance 必须为布尔值"}), 400
    if type_ == "restart":
        # 重启：env 必填且必须属于该项目；版本/构建类字段不适用，一律强制缺省
        if (rec.get("deploy_mode") or "container") == "static_archive":
            return jsonify({"error": f"服务「{rec['name']}」为静态发布（无容器），不支持重启"}), 400
        if not env:
            return jsonify({"error": "重启任务 env 必填"}), 400
        if not dbm.get_env_by_name(current_app.config["DB_PATH"], project_id, env):
            return jsonify({"error": "env 不属于该项目"}), 400
        rollback = auto_version = skip_build = no_git_tag = canary = False
        version = previous_version = ""
    elif auto_version and (version or previous_version):
        return jsonify({"error": "auto_version 与显式 version/previous_version 互斥"}), 400
    if release_maintenance and (type_ != "restart"
                                or (rec.get("deploy_mode") or "") != "war_tomcat"):
        # 仅 war_tomcat 重启接受该标记；其余模式一律拒绝，避免误传后被静默忽略
        return jsonify({"error": "release_maintenance 仅支持 WAR/Tomcat 服务重启"}), 400
    if rollback and canary:
        return jsonify({"error": "canary 与 rollback 互斥，回滚不支持灰度"}), 400
    if rollback:
        if not version and not previous_version:
            return jsonify({"error": "回滚需指定版本（version 或 previous_version）"}), 400
        # 回滚：deploy.py 语义 --previous-version 才是回滚目标，双字段冲突时 previous_version 优先；
        # version 兜底为目标版本（deploy.py/流水线均强制 version 非空，空值会使子进程直接失败）
        target = previous_version or version
        previous_version = target
        version = version or target
    try:
        version = validate_version(version, "版本号")
        previous_version = validate_version(previous_version, "上一版本号")
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "invalid_version"}), 400
    extra = []
    if auto_version:
        extra.append("--auto-version")
    if skip_build:
        extra.append("--skip-build")
    if no_git_tag:
        extra.append("--no-git-tag")
    if rollback:
        extra.append("--rollback")
    if canary:
        extra.append("--canary")
    if type_ == "restart" and release_maintenance:
        # WAR 重启消费该标记（重启后自动结束维护）；其余模式在执行器里忽略
        extra.append("--release-maintenance")
    # 发布窗口检查：按本次发布的环境/服务/服务器完整作用域匹配
    window = check_deploy_window(current_app.config["DB_PATH"], project_id,
                                 env=env, ref_type=type_, ref_id=ref_id)
    if window and window["block_level"] == "block":
        return jsonify({"error": f"当前处于封网窗口 '{window['name']}'，禁止发布"}), 403
    if window and window["block_level"] == "warn":
        if not force_window:
            return jsonify({"error": "window_warn",
                            "window": {"name": window["name"], "id": window["id"]}}), 409
        if type_ != "restart":
            extra.append("--force-window")
    try:
        task_id = dbm.create_task(current_app.config["DB_PATH"], project_id, type_,
                                  ref_id, rec["name"], env, version,
                                  previous_version, g.user["id"], extra=extra,
                                  action='rollback' if rollback else
                                  ('restart' if type_ == "restart" else 'deploy'))
    except dbm.ActiveTaskConflict as exc:
        return task_busy_response(exc.conflict)
    task = dbm.get_task(current_app.config["DB_PATH"], task_id)
    # 显式传本实例日志目录：同进程可能存在其它 app（测试），不依赖模块全局
    submit_task(current_app.config["DB_PATH"], task, extra,
                log_dir=current_app.config.get("LOG_DIR"))
    if type_ == "restart":
        audit("restart", "service", ref_id, {"name": rec["name"], "env": env})
    else:
        detail_version = version or previous_version
        if not detail_version and auto_version:
            detail_version = "auto"
        audit("deploy" if not rollback else "rollback", type_, ref_id,
              {"name": rec["name"], "env": env, "version": detail_version})
    return jsonify({"id": task_id, "status": "pending"}), 201


@deploy_bp.route("/services/<int:sid>/rollback-target", methods=["GET"])
@require_auth
def service_rollback_target(sid):
    """回滚抽屉「上一个版本」快捷查询：只读 service_host_state 缓存，不触发 SSH

    该缓存由各发布模式发布/回滚成功后统一回写（deploy.py:_record_host_state），
    语义即「当前版本的前一版」，跨主机取最近一次带基线的状态变更，避免新加入且
    尚无回滚基线的主机把整服务判成「无上一个版本」。无缓存时返回空串，前端据此
    禁用快捷勾选并提示手动填写。"""
    db_path = current_app.config["DB_PATH"]
    rec = dbm.get_record(db_path, "services", sid)
    if not rec:
        return jsonify({"error": "服务不存在"}), 404
    project_id = rec["project_id"]
    qp = request.args.get("project_id")
    if qp and str(qp) != str(project_id):
        return jsonify({"error": "服务不属于该项目"}), 404
    env = request.args.get("env", "")
    if env:
        if not dbm.get_env_by_name(db_path, project_id, env):
            return jsonify({"error": "环境不存在"}), 404
    else:
        env_obj = dbm.get_default_env(db_path, project_id)
        env = env_obj["name"] if env_obj else ""
    rows = dbm.list_host_state(db_path, project_id, env, rec["name"]) if env else []
    latest = None            # 全局最近一次状态变更（当前版本展示）
    latest_with_prev = None  # 最近一次带非空回滚基线的主机（回滚目标来源）
    for r in rows:
        ts = r.get("updated_at") or 0
        if latest is None or ts >= (latest.get("updated_at") or 0):
            latest = r
        if (r.get("previous_version") or "") and (
                latest_with_prev is None
                or ts >= (latest_with_prev.get("updated_at") or 0)):
            latest_with_prev = r
    return jsonify({
        "env": env,
        "current_version": (latest or {}).get("current_version") or "",
        "previous_version": (latest_with_prev or {}).get("previous_version") or "",
    })


@deploy_bp.route("/tasks")
@require_auth
def list_tasks():
    raw_pid = request.args.get("project_id")
    if raw_pid is not None:
        try:
            project_id = int(raw_pid)
        except (TypeError, ValueError):
            return jsonify({"error": "project_id 必须为整数"}), 400
    else:
        project_id = None
    limit = request.args.get("limit", 100, type=int)
    # SQLite LIMIT 必须非负；非法值回退默认
    if not isinstance(limit, int) or not (1 <= limit <= 500):
        limit = 100
    return jsonify(dbm.list_tasks(current_app.config["DB_PATH"], project_id, limit))


@deploy_bp.route("/tasks/<int:task_id>")
@require_auth
def task_detail(task_id):
    task = dbm.get_task(current_app.config["DB_PATH"], task_id)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify(task)


@deploy_bp.route("/tasks/<int:task_id>/log")
@require_auth
def task_log(task_id):
    task = dbm.get_task(current_app.config["DB_PATH"], task_id)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    offset = request.args.get("offset", 0, type=int)
    if not isinstance(offset, int) or offset < 0:
        offset = 0
    # 仅运行中/等待中的任务使用尾部截断（避免打开时从头逐块追赶导致卡顿）；
    # 已结束任务始终返回完整日志
    tail = task["status"] in ("running", "pending")
    text, new_offset, truncated = tail_log(task.get("log_file", ""), offset,
                                           tail=tail,
                                           log_dir=current_app.config.get("LOG_DIR"))
    return jsonify({"log": text, "offset": new_offset, "status": task["status"], "truncated": truncated})


@deploy_bp.route("/tasks/<int:task_id>/kill", methods=["POST"])
@require_auth
@require_role("admin", "operator")
def task_kill(task_id):
    task = dbm.get_task(current_app.config["DB_PATH"], task_id)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    ok = kill_task(task_id, current_app.config["DB_PATH"])
    if ok:
        audit("kill_task", "task", task_id, {"name": task["name"]})
    return jsonify({"killed": ok})


@deploy_bp.route("/tasks/<int:task_id>", methods=["DELETE"])
@require_auth
@require_role("admin", "operator")
def task_delete(task_id):
    task = dbm.get_task(current_app.config["DB_PATH"], task_id)
    if not task:
        return jsonify({"error": "任务不存在"}), 404
    ok, msg = dbm.delete_task(current_app.config["DB_PATH"], task_id)
    if not ok:
        return jsonify({"error": msg}), 400
    audit("delete_task", "task", task_id, {"name": task["name"]})
    return jsonify({"ok": True})
