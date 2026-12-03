# Worktree Pool CLI — 设计文档

版本：0.1（开发草案）

## 1. 背景与目标

为同一个 Git repository 建立固定、可复用的 Worktree 池，供开发者和多个 Coding Agent 使用。通过当前 checkout 的分支判断任务分配状态，避免反复创建目录以及重建 Unity Library、node_modules 等缓存。

非目标：任务调度服务、Agent 进程管理、自动合并、自动推送、数据库、TUI。第一版不要求自动创建 Worktree。

## 2. 核心约定

- 主 Worktree 与其他 Worktree 完全平等，编号从 wt-00 开始。
- 每个受管理的 Worktree 拥有唯一的专属空闲分支，例如 idle/wt-00、idle/wt-01。
- checkout 自己的空闲分支且工作区安全时，表示可领取；其他任务分支表示已分配。
- 已分配不代表 Agent 正在运行；CLI 不跟踪进程活跃度。
- 人工通过 Git 或 Lazygit 切换分支后，CLI 下次查询直接反映新状态。
- 空闲分支仅供本地使用，不推送、不用于开发。

## 3. 本地配置

登记保存在各 worktree 的 Git 管理目录下的 `wt-pool.config`，由 `git wtp register` 写入。Git 创建新工作树时不会复制该文件。工具通过以下命令定位管理目录。

```sh
git rev-parse --absolute-git-dir
```

文件中的 `wt.idleBranch` 绑定专属空闲分支，ID 从分支名提取。未登记的工作树不参与分配。对仍使用旧 `config.worktree` 的槽位，写操作在池锁内迁移本次选中的唯一登记。存在多个旧声明时，先确认实际归属并清除副本。

启用 extensions.worktreeConfig 前检查 core.worktree、core.bare 等配置是否需要迁移；第一版遇到不兼容配置应拒绝并提示人工处理，不自动迁移。要求 Git 支持 worktree config 和 porcelain -z。

共享目录通过以下命令定位：

```sh
git rev-parse --path-format=absolute --git-common-dir
```

在公共 Git 目录下使用 wt-pool/ 保存互斥锁等运行时文件，不保存任务状态。可选的 AGENTS.local.md 放在公共 Git 目录根部，供所有关联 Worktree 共享。

## 4. 状态模型

| 状态 | 判定 | 可领取 |
|---|---|---|
| IDLE | 已注册，当前分支等于自己的 idle 分支，工作区干净，无进行中的 Git 操作 | 是 |
| BUSY | 已注册，checkout 普通任务分支 | 否 |
| DIRTY | 当前为自己的 idle 分支，但存在未提交修改或非忽略的未跟踪文件 | 否 |
| BLOCKED | detached HEAD、merge/rebase/cherry-pick 等进行中、路径不可访问、prunable、Git 查询失败、错误的 idle 分支、重复注册等 | 否 |
| UNMANAGED | 未注册 | 否 |

Git 的 locked 标记用于防止 Worktree 被移动或清理，不代表任务占用。第一版可保守地将 locked Worktree 标记为 BLOCKED，并给出原因。

使用 git status --porcelain=v1 -z --untracked-files=all 检查干净状态；不将正常的 ignored 缓存视为脏文件。通过 git rev-parse --git-path 定位 MERGE_HEAD、CHERRY_PICK_HEAD、REVERT_HEAD、rebase-merge、rebase-apply、sequencer、BISECT_START 等操作标记。查询失败时 fail closed。

## 5. CLI 接口（MVP）

### wt list [--json]

从任意关联 Worktree 执行。调用 git worktree list --porcelain -z 获取路径、HEAD、分支等，再读取每个 Worktree 的独立配置和状态。按 ID 排序，未注册项排在末尾。

```text
ID     STATUS   BRANCH                  PATH
wt-00  IDLE     idle/wt-00              D:/game/main
wt-01  BUSY     fix/rendering           D:/game/wt-01
wt-02  DIRTY    idle/wt-02              D:/game/wt-02
```

JSON 输出示例（stdout 仅输出 JSON）：

```json
{"worktrees":[{"id":"wt-00","path":"D:/game/main","status":"IDLE","branch":"idle/wt-00","idleBranch":"idle/wt-00","reason":null}]}
```

### wt register <id>

注册当前 Worktree。ID 格式 wt- 后接至少两位数字，检查 ID 和 idle 分支唯一性。要求当前工作区干净、非 detached HEAD、无进行中的 Git 操作。创建专属 idle 分支（以当前 HEAD 为起点），保存 worktree config；默认不切换当前任务分支，避免意外释放已有任务。重复注册相同 ID 应幂等；不同 ID 应拒绝。用户可在确认任务结束后执行 release。失败时报告已完成步骤，不删除已有分支。

### wt acquire <branch> <base> [--id <id>] [--json]

在池中选择空闲 Worktree（默认 ID 最小者），从指定 base 创建任务分支并切换。例如：

```sh
wt acquire fix/shader-variant origin/devel/c3-4
```

在互斥锁内重新查询状态，验证 base 可解析为 commit、任务分支名合法且不属于 idle/ 命名空间、目标分支不存在。执行：

```sh
git -C <path> switch --no-overwrite-ignore -c <branch> <base>
```

成功后输出 Worktree 路径、ID、分支；JSON 模式输出结构化对象。CLI 不改变调用者 shell 的当前目录。base 使用本地已有 ref，不隐式 fetch。第一版不接管已有任务分支；可在后续增加显式 resume 命令。

### wt release [--id <id>]

默认释放当前 Worktree；指定 ID 时释放对应 Worktree。该命令本身代表用户或获授权 Agent 的释放意图。要求已注册、工作区干净、无进行中的 Git 操作、非 detached HEAD，且专属 idle 分支存在。

```sh
git -C <path> branch --no-track -f <idle-branch> HEAD
git -C <path> switch --no-overwrite-ignore <idle-branch>
```

保留任务分支和全部提交，不要求任务已合并或推送。已经处于干净 idle 状态时幂等成功。禁止自动 stash、reset、clean 或删除任务分支。切换失败则报告错误，不强制处理。

## 6. 并发与安全

所有修改池状态的 CLI 命令（register/acquire/release）使用同一个 Git Common Directory 下的跨进程互斥锁。锁覆盖状态检查到操作完成的整个过程。优先使用操作系统文件锁，进程退出后自动释放；避免仅靠 PID 文件判断存活。锁等待应有超时。Windows、Linux/WSL 混合访问同一池时，必须验证锁互操作性，否则限制为同一运行环境。

list 不必持有写锁，但结果仅是瞬时快照。acquire 必须在锁内重新检查，不能依赖此前 list 的结果。

人工 Git 命令不会遵守 CLI 的锁，因此不能保证与任意人工操作之间的原子性。约定并发自动分配期间不要手工切换候选 Worktree。Git 命令失败时不执行破坏性回滚；重新查询实际状态并报告。

保留 ignored 文件并不意味着它们永远不会受到分支切换影响；使用 --no-overwrite-ignore 避免覆盖冲突的忽略文件。不同分支的 Unity 缓存兼容性仍由 Unity 决定。

## 7. Agent 集成

在 ~/.codex/AGENTS.md 中加入全局引导（自定义约定，并非 Codex 原生自动加载）：

```markdown
When working inside a Git repository, resolve its common Git directory
using `git rev-parse --path-format=absolute --git-common-dir`.
If AGENTS.local.md exists there, read and follow it before performing tasks.
```

在 Git Common Directory 的 AGENTS.local.md 中加入：

```markdown
This repository uses a persistent worktree pool managed by `wt`.
Use `wt list --json` to inspect allocation status.
Use `wt acquire <branch> <base> --json` to claim a worktree when authorized.
Never modify an occupied worktree without authorization for its task.
Do not commit to idle branches or push them to a remote.
Use `wt release` only after task completion and authorized release.
Never discard changes or delete ignored caches to release a worktree.
```

Agent 领取后使用返回的绝对路径执行后续命令。规则不绑定 Codex，可复用于其他 Agent。

## 8. 实现建议

优先使用 Python 3 + argparse + subprocess，便于快速实现与测试；也可以根据发布需求选择 Go 或 Rust。语言尚未最终决定。互斥锁可使用经过验证的跨平台库。通过参数数组调用 Git，不拼接 shell 命令；支持空格、Unicode 路径和 NUL 分隔输出。

建议模块：git_adapter（Git 调用与解析）、pool（状态推导和操作）、locking（互斥）、cli（参数与输出）。不引入服务端或数据库。

建议退出码：0 成功，1 Git 或环境错误，2 参数错误，3 无可用 Worktree，4 安全条件不满足，5 锁超时。错误信息写 stderr。

## 9. 验收测试

使用临时 Git repository 和真实 git worktree 进行集成测试，不依赖实际 Unity 工程。

- 主 Worktree wt-00 与 linked Worktree 注册、查询、领取、释放行为一致。
- 从任意 Worktree 查询得到同一池；未注册 Worktree 不被领取。
- 人工切换回专属 idle 分支后状态立即变为 IDLE（前提是干净）。
- tracked 修改、staged 修改、非忽略的 untracked 文件均阻止释放和空闲领取。
- ignored Library/ 模拟缓存释放前后内容一致；冲突的 ignored 文件不被覆盖。
- detached HEAD、merge/rebase、无效路径、重复 ID、错误 idle 分支不可领取。
- 两个并发 acquire 不能成功领取同一个 Worktree；无剩余 slot 时返回明确错误。
- 进程异常退出后锁可恢复；Git 操作失败后状态可重新查询。
- release 不删除任务分支及其提交；不存在的 base 或已存在的任务分支不触发破坏性操作。
- 支持包含空格和 Unicode 的路径；JSON 输出可被程序直接解析。

## 10. 开发顺序与后续范围

1. Spike：验证 Git Worktree Config、主 Worktree 行为、porcelain -z、ignored 文件保护和跨平台锁。
2. 实现 list 与 register，完成状态判定测试。
3. 实现 acquire 与 release，加上并发锁和安全测试。
4. 编写 README、安装方式、Agent 集成示例。
5. 后续按实际需要增加 wt add、unregister、resume、doctor 或 shell 集成；不提前实现。

## 11. 尚未确认的设计决策

- CLI 名称暂定 wt，发布前检查与已有命令的冲突。
- Python 为建议实现语言，不是已确定要求。
- register 默认不切换分支、acquire 按最小 ID 选择、locked 保守阻塞、退出码等属于本草案补充的默认行为，可在开发前调整。
- Windows 与 WSL 同时操作同一个池的锁语义尚未实测。
- 本文是设计文档，不代表已有实现或测试结果。
