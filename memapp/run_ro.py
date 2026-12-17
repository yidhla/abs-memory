#!/usr/bin/env python3
"""只读 MCP（8773）：复用 8771 的全部实现，只裁掉写工具。

不另写工具实现——工具签名、检索口径与 8771 完全一致，新增工具自动继承。
启动配置统一走 server.serve()，避免两个入口各写一份。
"""
import memface
import server
import os

RO_PORT = int(os.environ.get("ABS_MEM_RO_PORT", "8773"))

WRITE = ("abs_memory_edit", "abs_memory_asset", "abs_memory_admin")
m = memface.mcp
for _n in WRITE:
    try:
        m.remove_tool(_n)
    except Exception as e:
        print("remove %s: %s" % (_n, e), flush=True)
print("ro tools:", sorted(t.name for t in m._tool_manager.list_tools()), flush=True)
try:
    import notelog
    notelog.note("mem-ro 启动 port=%d tools=%d" % (RO_PORT, len(m._tool_manager.list_tools())),
                 level="notice", data={"sub": "start", "pid": os.getpid()})
except Exception:
    pass
server.serve(m, RO_PORT, "127.0.0.1")
