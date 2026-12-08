"""brandvault_api —— AI 侧 HTTP 服务层（FastAPI）。

契约：docs/api-contract.md。核心库 brandvault/ 保持零第三方依赖，依赖只加在本包。

分层：
- schemas.py   pydantic 模型 = 契约（禁止 dict 裸返回）
- errors.py    统一错误体 {error_code, message, retryable}
- objects.py   对象存储抽象（只接收 object_key，不接收文件流）
- tasks.py     任务表 + 执行器接口（MVP：SQLite + 线程池，可替换为 DBOS / Redis Stream）
- service.py   业务逻辑，不依赖 FastAPI，可单测
- app.py       路由；全部用同步 def，由线程池执行，重活交给执行器
"""

__version__ = "0.1.0"
