"""
@Time : 2026/11/27 13:58
@Author : yuxin
@module : 面试回信 Worker 包。
@description : 组织面试回信进程、Agent 和 Worker 专用业务服务。
@highlights : 将邮件回信处理与招聘主流程隔离，Worker 内部独立维护收件和协商逻辑。
@problem : 该包需要独立进程运行，不由 API 生命周期启动。
"""
