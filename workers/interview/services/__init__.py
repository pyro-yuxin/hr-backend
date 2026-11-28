"""
@Time : 2026/11/27 13:58
@Author : yuxin
@module : 面试回信 Worker 服务包。
@description : 管理回信收件、任务队列、邮箱适配和面试协商业务。
@highlights : 服务只为面试回信 Worker 提供能力，与招聘主流程保留独立实现。
@problem : 外部日历和邮件结果不确定时必须依赖持久化状态人工核对。
"""
