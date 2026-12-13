图形界面回归说明
=================

tests/ 里是 PMWorkbench 的离屏 GUI 回归，不启动真实窗口（QT_QPA_PLATFORM=offscreen），
不会读写你的正式数据目录（每个用例用 tests/_tmp 下的临时目录）。

怎么跑
------
双击 tests\run_tests.bat；或在包目录执行：
    set QT_QPA_PLATFORM=offscreen
    .\_env\Scripts\python.exe -m unittest discover -s tests -v

覆盖什么
--------
- test_ui_pages.py：六个页面空态能建起来；1100×760 / 1920×1080 切页不崩。
- test_ui_flows.py：建项目→列表出现卡片；设置页四个推送渠道且无“操作人”；
  发货对话框可构建；删发货记录先进回收站。
- test_push.py：四种推送渠道的 URL/请求体/错误解析（本地模拟，不发真实请求）。
- test_backup.py：备份→改动→从备份恢复，内容原样回来（数据库需先关闭）。

约定
----
- 用例失败时截图落在 tests\_artifacts\，可连同输出一起提交。
- 新增页面/对话框时，至少补一条“能构建 + 关键控件存在”的用例。
- 不要在这些用例里连外网或写正式数据目录。
