"""FastAPI 对话服务包。

模块级只保留常量与类型定义：所有可变状态（settings / 存储 / 指标 / 限流器 /
编排器）都挂在 app.state，由 api/deps.py 通过 Depends 注入。

为什么不在这里 import agent.agent
    model/model_factory.py 顶层执行 os.environ["DASHSCOPE_API_KEY"]，
    导入即要求环境变量齐备。放在模块级会让「缺 key 时连健康检查都起不来」，
    因此编排层一律在 lifespan 内延迟导入并允许降级启动。
"""

from __future__ import annotations

API_PREFIX = "/api"
ASSISTANT_NAME = "客服小云"      # 与 app.py 保持一致，落库时作为 sender_id