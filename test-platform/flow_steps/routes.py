"""本模块的四个接口。平台能力由 server 传入，这里不导入 server。"""

from urllib.parse import parse_qs

from flow_steps import rerun


def install(get, post, host, run_detail, with_evidence):
    """注册接口。host 是 rerun.Host；run_detail 与 with_evidence 用于读一次运行的步骤。"""

    def read(path, action):
        @get(path)
        def handle(handler, parsed, _qs):
            try:
                answer(handler, lambda: action(parse_qs(parsed.query, keep_blank_values=True)))
            except ValueError as exc:
                handler._json(400, {"ok": False, "error": str(exc)})

    def answer(handler, action):
        """只处理本模块自己的拒绝；POST 的编号冲突（409）与参数错误（400）由平台统一答复。"""
        try:
            handler._json(200, {"ok": True, "data": action()})
        except rerun.RerunRejected as exc:
            handler._json(exc.status, {"ok": False, "code": exc.code, "error": exc.reason})

    def steps(query):
        if set(query) != {"id"} or len(query["id"]) != 1:
            raise ValueError("只接受一个 id 参数")
        detail = run_detail(query["id"][0])
        if detail is None:
            raise rerun.RerunRejected(404, "run 不存在")
        kept = with_evidence([case["caseResultId"] for case in detail["cases"]])
        for case in detail["cases"]:
            case["hasEvidence"] = case["caseResultId"] in kept
        return detail

    read("/api/history/steps", steps)
    read("/api/history/step-evidence", lambda query: rerun.step_evidence(host, query))
    read("/api/history/rerun-check", lambda query: rerun.rerun_check(host, query))

    @post("/api/history/rerun")
    def handle_rerun(handler, _path, data):
        answer(handler, lambda: rerun.rerun(host, data))
