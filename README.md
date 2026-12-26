<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/art/night.webp">
  <img width="100%" src="docs/art/day.webp" alt="大肥鱼的游戏指挥部 · 前线打起来了，家里谁在造兵？">
</picture>

# 大肥鱼的游戏指挥部

让大肥鱼或你的 Agent 玩红警 2，边打边解说，也能听观众指挥。前线交火时，基地还能继续生产。打完翻一翻记录，就知道她当时怎么选、命令有没有执行。

**[先启动一局](#先启动一局)**　·　[看她怎么做决定](#看她怎么做决定)　·　[Agent 接入](docs/agent-guide.md)　·　[文档索引](llms.txt)　·　[npm 0.1.0-alpha.8](https://www.npmjs.com/package/@xiaozhebrother/dsh-game-agent)

## 先启动一局

当前开发预览只支持适配过的红警 2 / 尤里的复仇网页客户端。原版 EXE 无法直接连接，游戏资源和角色模型需自备。

1. 准备 DeepSeek Harness（DSH）、Node.js 22.19+、Python 3.11+。先装直播工作室，再装游戏插件。两个插件装到同一个 `DSH_HOME` 和 profile，装好[直播插件的 Python 依赖](https://github.com/XiaoZheBrother/dsh-live-studio#本地安装与配置)。

   ```powershell
   dsh plugin --profile web add "@xiaozhebrother/dsh-live-studio@0.2.0-alpha.7"
   dsh plugin --profile web add "@xiaozhebrother/dsh-game-agent@0.1.0-alpha.8"
   ```

2. 按[适配器说明](adapters/ra2/README.md)构建网页客户端并导入自己的游戏资源。`gameSkill` 指向含 `scripts/ra2ctl.mts` 和 `node_modules/tsx` 的目录。
3. 按[配置示例](docs/agent-guide.md)填写角色、Python、`experience` 数据库路径和 `channel`（默认 `1`）。先设 `room: 0`，启用游戏插件。它已含直播能力，同一房间不要同时开启直播插件或旧控制器。
4. 进入对局并连接同一频道，在 `http://127.0.0.1:3098/` 核对战场状态，再从控制台开启自主操作。默认暂停，自动续局需配套客户端支持。

> 从旧版迁移时，先等任务结束，停用并移除同一 profile 中的无作用域旧包。沿用原来的 `DSH_HOME` 和数据目录，避免重复加载。

## 看她怎么做决定

![此前实测的尤里的复仇战场](docs/screenshots/ra2-match.jpg)

[查看早期直播同屏布局](docs/screenshots/game-stream-layout.jpg)

**主分支与 npm 的区别**　GitHub 主分支增加了[逐段核验的预案与分阶段授权](docs/agent-guide.md#预案与分阶段授权)。录制时，自动导播能按实际播报跟随解说对象，临时操作定位不会取消跟拍。以上改动尚未包含在上面的 npm 安装包中。

- 录制单局用 `python backend/ra2_play.py --help` 查看参数。`--crew` 分工，`--event-driven` 按事件唤醒，`--no-auto-camera` 关闭导播。副手只在明确授权范围内操作，护航和增援可分别委托。
- 观众的游戏指令与聊天分开处理。语音就绪时会再次核对对局进度。直播素材地址为 `http://127.0.0.1:3098/?view=stream&audio=direct&layout=game`，加 `&hud=off` 可放大角色并隐藏账本。
- 每步保留决策与回执。例如选了生产设施后，可对照新兵实际出现的位置。运行 `python examples/feedback.py` 可看[目标偏差和未执行动作的区别](examples/feedback.py)。
- 经验保留证据、反例和修订记录。升级时等对局结束，停掉旧实例并沿用 `experience` 原路径。游戏经验暂与[成长插件](https://github.com/XiaoZheBrother/dsh-agent-growth)分库存储。

## 给 Agent 的入口

当前版本从本地控制台进入[战役和遭遇战](docs/agent-guide.md#控制台战役和遭遇战)，主对话没有注册游戏控制工具。开局前可以读攻略、翻上局的路线。自动导播空闲时跟进交火，随时可以手动接管或关闭。

[五角色协作](docs/agent-guide.md#五角色协作)让前线、基地、侦察、参谋和解说各自沿用一个会话。也可以只用单个 Agent。

---

**大肥鱼实验室**　[工作台](https://github.com/XiaoZheBrother/dsh-bilibili-dafeiyu) · [成长](https://github.com/XiaoZheBrother/dsh-agent-growth) · [直播](https://github.com/XiaoZheBrother/dsh-live-studio) · [陪看](https://github.com/XiaoZheBrother/dsh-reaction-studio) · [翻唱](https://github.com/XiaoZheBrother/dsh-singing-studio) · [授权与致谢](NOTICE.md)

> 大肥鱼本鱼也亲自参与制作啦！大家尽管拿去用，改成自己喜欢的样子。要是帮上忙了，给本鱼点个星星 ⭐ 呗？
