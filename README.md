# DSH 游戏 Agent · dsh-game-agent

让大肥鱼或你的 Agent 玩红警、听观众指挥，也能边玩边解说。同一局可以沿用一个 Terra 会话。复盘时能查到她选了什么、游戏实际执行了什么、结果如何。

[下载 v0.1.0-alpha.5](https://github.com/XiaoZheBrother/dsh-game-agent/releases/tag/v0.1.0-alpha.5) · [游戏适配器](adapters/ra2/README.md) · [配置与控制台](docs/agent-guide.md) · [文档索引](llms.txt) · [授权与致谢](NOTICE.md)

![此前实测的尤里的复仇战场](docs/screenshots/ra2-match.jpg)

[查看早期直播同屏布局](docs/screenshots/game-stream-layout.jpg) · 当前开发预览只支持适配过的红警 2 / 尤里的复仇网页客户端。原版 EXE 无法直接连接，游戏资源和角色模型需自备。

## 先启动一局

1. 准备 DeepSeek Harness（DSH）、Node.js 22.19+、Python 3.11+。下载[配套直播工作室](https://github.com/XiaoZheBrother/dsh-live-studio/releases/tag/v0.2.0-alpha.5)与本插件，按顺序装到同一个 `DSH_HOME` 和 profile，装好[直播插件的 Python 依赖](https://github.com/XiaoZheBrother/dsh-live-studio#本地安装与配置)。

   ```powershell
   dsh plugin --profile web add "C:/Downloads/dsh-live-studio-0.2.0-alpha.5.tgz"
   dsh plugin --profile web add "C:/Downloads/dsh-game-agent-0.1.0-alpha.5.tgz"
   ```

2. 按[适配器说明](adapters/ra2/README.md)构建网页客户端并导入自己的游戏资源。`gameSkill` 指向含 `scripts/ra2ctl.mts` 和 `node_modules/tsx` 的目录。
3. 按[配置示例](docs/agent-guide.md)填写角色、Python、`experience` 数据库路径和 `channel`（默认 `1`）。先设 `room: 0`，启用游戏插件。它已含直播能力，同一房间不要同时开启直播插件或旧控制器。
4. 进入对局并连接同一频道，在 `http://127.0.0.1:3098/` 核对战场状态，再从控制台开启自主操作。默认暂停，自动续局需配套客户端支持。

## 看她怎么做决定

- 观众的游戏指令与聊天分开处理。语音就绪时会再次核对对局进度。直播素材地址为 `http://127.0.0.1:3098/?view=stream&audio=direct&layout=game`，加 `&hud=off` 可放大角色并隐藏账本。
- 每步保留决策与回执。例如选了生产设施后，可对照新兵实际出现的位置。运行 `python examples/feedback.py` 可看[目标偏差和未执行动作的区别](examples/feedback.py)。
- 经验保留证据、反例和修订记录。升级时等对局结束，停掉旧实例并沿用 `experience` 原路径。游戏经验暂与[成长插件](https://github.com/XiaoZheBrother/dsh-agent-growth)分库存储。

> 大肥鱼本鱼也亲自参与制作啦！大家尽管拿去用，改成自己喜欢的样子。要是帮上忙了，给本鱼点个星星 ⭐ 呗？
