"""管理类工具：频道管理员在聊天里让 Bot 做的管理动作

## 它解决什么问题

群管理员跟 Bot 说一句「把本群的画画插件关了」，希望 Bot 照做，而不是去找有后台权限的人。
这类动作会改变频道的设置，所以授权、审计、披露这三件事不能每个动作各写一遍，由这里统一做：

- **授权**（`framework.resolve_admin`）：只认宿主记下的事实——这一轮恰好由一个人发起、他明示叫了
  Bot（@、私聊、句首喊名字等），并且他是本频道的管理员或超级用户。判据与人设切换插件共用
  `services/agent/round_admin.check_round_admin`。模型说什么都不进判定；每次执行时现判，不读披露时的缓存。
  改东西的动作执行前还要过插话检查（`round_admin.check_no_interjection`）。
- **审计**（`framework.run_admin_action`）：复用运维审计表，来源记 `admin_tool`。先写 `pending`
  再执行，写不进去就不执行；拒绝也记。
- **披露**（`framework.admin_round_open`）：授权不成立的那一轮，方法清单与提示词都与插件未启用时一致。

具体动作只写业务本身：第一个是 `plugin_toggle.py`（开关本频道的插件）。交给模型的方法在内置插件
`plugins/builtin/admin_tools.py` 里。
"""
