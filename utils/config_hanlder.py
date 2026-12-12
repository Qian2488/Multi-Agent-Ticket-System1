from utils.path_tools import get_abs_path
import os
import yaml

"""
找到配置文件，并读取文件内容
"""

def load_rag_config(config_file: str=get_abs_path("config/rag.yml"),encoding = "utf-8"):
    with open(config_file,'r',encoding=encoding) as f:
        return yaml.load(f,Loader=yaml.FullLoader)

def load_chroma_config(config_file: str=get_abs_path("config/chroma.yml"),encoding = "utf-8"):
    with open(config_file,'r',encoding=encoding) as f:
        return yaml.load(f,Loader=yaml.FullLoader)

def load_mysql_config(config_file: str=get_abs_path("config/mysql.yml"),encoding = "utf-8"):
    """数据库配置。环境变量可切换库与连接目标，供评测 / 容器部署使用。

    不设任何 CS_MYSQL_* 时行为与改造前完全一致（完全等于配置文件）：
      CS_MYSQL_DATABASE=agent_cs_shop_eval  覆盖 database
      CS_MYSQL_HOST=mysql                   覆盖 host（docker-compose 服务名）
      CS_MYSQL_PORT=3306                    覆盖 port
      CS_MYSQL_USER=cs_app                  覆盖 user
      CS_MYSQL_PASSWORD=***                 覆盖 password（允许显式置空）
    """
    with open(config_file,'r',encoding=encoding) as f:
        conf = yaml.load(f,Loader=yaml.FullLoader) or {}

    database = str(os.getenv("CS_MYSQL_DATABASE") or "").strip()
    if database:
        conf["database"] = database

    host = str(os.getenv("CS_MYSQL_HOST") or "").strip()
    if host:
        conf["host"] = host

    port = str(os.getenv("CS_MYSQL_PORT") or "").strip()
    if port.isdigit():
        conf["port"] = int(port)

    user = str(os.getenv("CS_MYSQL_USER") or "").strip()
    if user:
        conf["user"] = user

    # 密码允许显式置空（无口令的本地实例），因此判断"变量是否存在"而不是"是否非空"
    password = os.getenv("CS_MYSQL_PASSWORD")
    if password is not None:
        conf["password"] = password
    return conf

def load_model_config(config_file: str=get_abs_path("config/model.yml"),encoding = "utf-8"):
    with open(config_file,'r',encoding=encoding) as f:
        return yaml.load(f,Loader=yaml.FullLoader)
    
def load_prompts_config(config_file: str=get_abs_path("config/prompts.yml"),encoding = "utf-8"):
    with open(config_file,'r',encoding=encoding) as f:
        return yaml.load(f,Loader=yaml.FullLoader)
    
def load_agent_config(config_file: str=get_abs_path("config/agent.yml"),encoding = "utf-8"):
    with open(config_file,'r',encoding=encoding) as f:
        return yaml.load(f,Loader=yaml.FullLoader)

def load_routing_config(config_file: str=get_abs_path("config/routing.yml"),encoding = "utf-8"):
    """分层路由配置。环境变量可覆盖关键项，评测用 --routing-mode 只需改环境变量，不用改文件

    ROUTING_MODE=legacy|layered        覆盖 routing.mode
    ROUTING_DECISION_BASE_URL=http://…  覆盖 decision_model.base_url
    """
    with open(config_file,'r',encoding=encoding) as f:
        conf = yaml.load(f,Loader=yaml.FullLoader) or {}

    routing = conf.setdefault("routing", {})
    mode = str(os.getenv("ROUTING_MODE") or "").strip().lower()
    if mode in ("legacy", "layered"):
        routing["mode"] = mode

    base_url = str(os.getenv("ROUTING_DECISION_BASE_URL") or "").strip()
    if base_url:
        conf.setdefault("decision_model", {})["base_url"] = base_url

    return conf

def load_observability_config(config_file: str=get_abs_path("config/observability.yml"),encoding = "utf-8"):
    """可观测性配置（LangSmith）。文件缺失时返回 {}，tracing 视为未启用

    LANGSMITH_TRACING / LANGSMITH_PROJECT / LANGSMITH_ENDPOINT 的环境变量覆盖
    统一在 utils/tracing.py 里处理（那里还要兜底 API key 与新旧变量名兼容）。
    """
    if not os.path.exists(config_file):
        return {}
    with open(config_file,'r',encoding=encoding) as f:
        return yaml.load(f,Loader=yaml.FullLoader) or {}

def load_api_config(config_file: str=get_abs_path("config/api.yml"),encoding = "utf-8"):
    """FastAPI 服务配置。文件缺失时返回 {}，由 api/settings.py 走代码默认值

    CS_API_HOST=0.0.0.0            覆盖 server.host
    CS_API_PORT=8000               覆盖 server.port
    CS_API_WORKERS=1               覆盖 server.workers
    CS_API_RPM=60                  覆盖 rate_limit.rpm
    CS_SESSION_TTL_HOURS=24        覆盖 session.ttl_hours
    """
    if not os.path.exists(config_file):
        conf: dict = {}
    else:
        with open(config_file,'r',encoding=encoding) as f:
            conf = yaml.load(f,Loader=yaml.FullLoader) or {}

    server = conf.setdefault("server", {})
    host = str(os.getenv("CS_API_HOST") or "").strip()
    if host:
        server["host"] = host
    port = str(os.getenv("CS_API_PORT") or "").strip()
    if port.isdigit():
        server["port"] = int(port)
    workers = str(os.getenv("CS_API_WORKERS") or "").strip()
    if workers.isdigit():
        server["workers"] = int(workers)

    rpm = str(os.getenv("CS_API_RPM") or "").strip()
    if rpm.isdigit():
        conf.setdefault("rate_limit", {})["rpm"] = int(rpm)

    ttl = str(os.getenv("CS_SESSION_TTL_HOURS") or "").strip()
    if ttl.isdigit():
        conf.setdefault("session", {})["ttl_hours"] = int(ttl)

    return conf

rag_conf = load_rag_config()
chroma_conf = load_chroma_config()
mysql_conf = load_mysql_config()
model_conf = load_model_config()
prompts_conf = load_prompts_config()
agent_conf = load_agent_config()
routing_conf = load_routing_config()
api_conf = load_api_config()
observability_conf = load_observability_config()

if __name__ == "__main__":
    print(mysql_conf)
    print(rag_conf["chat_model"])
    print(routing_conf["routing"]["mode"])
    print(api_conf)
