#!/usr/bin/env python3
import server
import memface
try:
    print("startup reindex:", server.reindex_all(), flush=True)
except Exception as e:
    print("startup reindex skipped:", e, flush=True)
try:
    import os
    import notelog
    notelog.note("mem-mcp 启动 port=%s tools=%d" % (
        server.CFG.get("port", 8771), len(memface.mcp._tool_manager.list_tools())),
        level="notice", data={"sub": "start", "pid": os.getpid()})
except Exception:
    pass
server.serve(memface.mcp, server.CFG.get("port", 8771))
