"""后台管理界面（独立入口 back_stage_app.py 的实现包）。

分层约定
    admin/pages/*   页面层：只做布局、表单与状态渲染，不写 SQL。
    admin/service.py 业务服务层：服务端鉴权、数据范围注入、事务与审计。
    admin/repo.py   数据访问层：参数化 SQL 与分页，不 import streamlit。

本包__init__ 刻意保持为空：service_app 需要 import admin.permissions 做数据范围判定，
不能让这个导入顺带把 Streamlit 页面模块拉进来。
"""