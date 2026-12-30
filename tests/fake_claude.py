#!/usr/bin/env python3
# 測試用的假 Claude Code：用真的 PrusaSlicer 切片，照 SLICING_GUIDE.md 的格式寫結果。
import json, os, subprocess, sys, glob, shutil, time
def ev(**k): print(json.dumps(k), flush=True)
assert "-p" in sys.argv
# 記錄用哪種認證（測試訂閱優先、API key 備援）
_auth = "api" if "--bare" in sys.argv else "oauth" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else "none"
if os.environ.get("FAKE_AUTH_LOG"):
    with open(os.environ["FAKE_AUTH_LOG"], "a") as fh:
        fh.write(f"{_auth} api_key={'ANTHROPIC_API_KEY' in os.environ} oauth={'CLAUDE_CODE_OAUTH_TOKEN' in os.environ}\n")
if _auth == "oauth" and os.environ.get("FAKE_OAUTH_EXPIRED") == "1":
    print(json.dumps({"type": "result", "is_error": True, "result": "OAuth token has expired. Please run /login"}))
    sys.exit(1)
# 記錄指定的模型；FAKE_MODEL_DOWN 列出的模型當作額度用完
_model = sys.argv[sys.argv.index("--model") + 1] if "--model" in sys.argv else ""
if os.environ.get("FAKE_MODEL_LOG"):
    with open(os.environ["FAKE_MODEL_LOG"], "a") as fh:
        _k = json.loads(sys.argv[sys.argv.index("--json-schema") + 1])["properties"] if "--json-schema" in sys.argv else {}
        fh.write(("review" if "pass" in _k else "analyse" if "photo_observations" in _k else "camera" if "confirmed" in _k
                  else "other" if _k else "agent") + f" {_model} {_auth}\n")
if _model and _model == os.environ.get("FAKE_MODEL_DOWN"):
    print(json.dumps({"type": "result", "is_error": True, "result": "You've hit your Opus limit"}))
    sys.exit(1)
if "--json-schema" in sys.argv:
    schema = json.loads(sys.argv[sys.argv.index("--json-schema") + 1])
    keys = set(schema["properties"])
    prompt = sys.argv[sys.argv.index("-p") + 1]
    if "confirmed" in keys:   # 攝影機異常確認
        ok = os.environ.get("FAKE_CAM_CONFIRM", "1") == "1"
        out = {"confirmed": ok, "problem": "脫板" if ok else "無", "description": "模型已經離開平台" if ok else "反光造成誤判",
               "recommend_pause": ok, "problem_class": "detached" if ok else "normal"}
    elif "photo_observations" in keys:   # 看照片和回饋提出修正
        out = {"summary": "左前角翹邊，加 Brim 並降低第一層速度", "photo_observations": ["左前角第一層翹起約 2 mm"],
               "diagnosis": ["貼床面積小又沒有 Brim"], "changes": [{"item": "Brim", "from": "0", "to": "5 mm", "reason": "增加貼床"}],
               "questions": ["平台最近有清潔嗎？"], "lessons": ["底面小於 400 mm² 的模型要加 Brim"]}
    elif "pass" in keys:      # 審查
        mode = os.environ.get("FAKE_REVIEW", "pass_016")
        ok = mode == "pass" or (mode == "pass_016" and '"layer_height": 0.16' in prompt)
        out = {"pass": ok, "issues": [] if ok else ["層高 0.2 對這個模型太粗"],
               "suggestions": [] if ok else ["layer_height 改 0.16"],
               "lessons": [] if ok else ["有細節的小模型層高用 0.16 以下", "有細節的小模型層高用 0.16 以下"]}
    elif "rules" in keys and "錯題" in prompt:   # 依考題的錯題改規則
        if os.environ.get("FAKE_PROPOSE_LOG"):
            open(os.environ["FAKE_PROPOSE_LOG"], "w").write(prompt)
        out = {"rules": ["貼床面積最大而且懸空是 0 的方向優先"], "removed": [{"rule": "舊規則", "reason": "太模糊"}],
               "summary": "方向沒有看貼床面積"}
    elif "rules" in keys:   # 整理 lessons
        rules = [l.split(". ", 1)[1] for l in prompt.split("規則清單：")[1].splitlines() if l[:1].isdigit() and ". " in l]
        out = {"rules": rules[: max(1, len(rules) // 2)], "removed": [{"rule": r, "reason": "重複"} for r in rules[len(rules) // 2:]],
               "summary": "合併重複規則"}
    else:                   # 使用建議
        out = {"summary": "根據測試資料", "sections": [{"title": "材質", "tips": ["一般用 PLA"]}]}
    print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.01, "structured_output": out,
                      "usage": {"input_tokens": 1200, "output_tokens": 80}, "num_turns": 1,
                      "modelUsage": {_model or "claude-sonnet-5-5": {"inputTokens": 1200, "outputTokens": 80}}}))
    sys.exit(0)
_p = sys.argv[sys.argv.index("-p") + 1]
if _p.startswith("請依照下面的設計說明"):     # 用文字描述產生零件；FAKE_DESIGN 是每次呼叫依序要做的事
    if os.environ.get("FAKE_DESIGN_LOG"):
        open(os.environ["FAKE_DESIGN_LOG"], "a").write(_p.split("\n---\n")[0] + "\n=====\n")
    steps = os.environ.get("FAKE_DESIGN", "good").split(",")
    n = int(open(".n").read()) if os.path.exists(".n") else 0
    open(".n", "w").write(str(n + 1))
    step = steps[min(n, len(steps) - 1)]
    ev(type="assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "sculta eval box.sculta"}}]})
    body = {"good": "p = box(40, 30, 10, z0=0) | cut(cyl(3, 40))", "wide": "p = box(60, 30, 10, z0=0) | cut(cyl(3, 40))",
            "gap": "p = box(20, 20, 20) | add(box(20, 20, 20), at=(40, 0, 0))", "thin": "p = box(40, 40, 0.3)",
            "big": "p = box(300, 20, 20)", "syntax": "p = box(1, 2", "meters": None, "lid": "p = box(40, 30, 10, z0=0)"}
    if step == "cannot":
        json.dump({"status": "cannot", "message": "這個工具做不出公仔"}, open("design.json", "w"))
    elif step != "nofile":
        open("box.sculta", "w").write("p = box(0.04, 0.03, 0.4)\n" if step == "meters" else f'units("mm")\n{body[step]}\n')
        parts = [{"file": "box.sculta", "name": "盒身"}]
        if step == "lid":
            open("lid.sculta", "w").write('units("mm")\nlid = box(40, 30, 2, z0=0)\n')
            parts.append({"file": "lid.sculta", "name": "蓋子"})
        json.dump({"status": "ok", "title": "測試盒", "summary": "放桌上的盒子", "parts": parts, "assumptions": ["壁厚 2 mm"],
                   "notes": []}, open("design.json", "w"), ensure_ascii=False)
    ev(type="result", is_error=False, total_cost_usd=0.1, result="done", modelUsage={_model or "default": {"costUSD": 0.1}})
    sys.exit(0)
req = json.load(open("request.json"))
assert "--allowedTools" in sys.argv
ev(type="system", subtype="init")
if req["url"] and not glob.glob("input/*"):
    ev(type="assistant", message={"content": [{"type": "tool_use", "name": "WebFetch", "input": {}}]})
    json.dump({"status": "download_failed", "message": "Printables 需要登入才能下載"}, open("result.json", "w"))
    open("README.md","w").write("# 作者建議\n- PLA 0.2mm\n")
    ev(type="result", is_error=False, total_cost_usd=0.05, result="done"); sys.exit(0)
os.makedirs("stl", exist_ok=True); os.makedirs("gcode", exist_ok=True)
src = glob.glob("input/*.stl")[0] if glob.glob("input/*.stl") else sorted(glob.glob("stl/*.stl"))[0]
if src.startswith("input"): shutil.copy(src, "stl/model.stl")
ev(type="assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "python3 x/stltools.py info stl/model.stl"}}]})
time.sleep(1)
layer = "0.12" if "0.12" in req.get("feedback","") else "0.2"
ev(type="assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "prusa-slicer --export-gcode ..."}}]})
subprocess.run(["prusa-slicer","--export-gcode","--load",req["profile"],"--layer-height",layer,"--brim-width","5","-o","gcode/test-cube.gcode","stl/model.stl"],check=True,capture_output=True)
subprocess.run(["prusa-slicer","--export-stl","--rotate-x","90","-o","stl/test-cube_oriented.stl","stl/model.stl"],check=True,capture_output=True)
open("README.md","w").write(f"# 測試方塊\n層高 {layer}\n")
json.dump({"status":"ok","message":"ok","name":"test-cube","title":"測試方塊","category":"測試與校正",
  "gcode":["gcode/test-cube.gcode"],"preview_stl":"stl/test-cube_oriented.stl",
  "settings":{"orientation":"原始方向","layer_height":float(layer),"infill":"15%","supports":"無","brim_mm":5,"material":"PLA"},
  "reasons":["方塊底面平整，不需要支撐"],"warnings":[]}, open("result.json","w"), ensure_ascii=False)
ev(type="result", is_error=False, total_cost_usd=0.12, result="done", modelUsage={_model or "default": {"costUSD": 0.12}})
