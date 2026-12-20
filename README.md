## 🚀 Bot-hosting 自动续期（GitHub Actions）

这是一个基于 GitHub Actions 的自动化脚本，用于定时登录自动续期 [Bot-hosting](https://bot-hosting.net) 服务。

⚠️ 有cf盾,太垃圾的机房节点可能过不了，建议用稍微干净点的节点,[B2proxy住宅代理](https://www.b2proxy.com/signup?code=0F5133)

━━━━━━━━━━━━━━━━━━━━━━

### 之前用Discord Token登录的方式仍然可用，Discord token有时会变化，用账号密码更稳定。

━━━━━━━━━━━━━━━━━━━━━━

### 🔐 Secrets 配置说明

| Secret 名称         | 是否必填 | 说明                                              |
|---------------------|----------|---------------------------------------------------|
| EMAIL              | ✅ 必填  | 登录和通知使用的Email,必须填写                          |
| PASSWORD           | ✅ 必填  | 登录密码,必填,在控制台右上角头像里去设置                 |
| NODE_LINK          | ❌ 可选  | 代理链接：单节点（vless:// vmess:// trojan:// hysteria2:// tuic:// anytls:// socks5://）或订阅链接（https://...，自动解析多节点、urltest 选延迟最低的）|
| TG_BOT_TOKEN       | ❌ 可选  | Telegram Bot Token（用于发送通知）                      |
| TG_CHAT_ID         | ❌ 可选  | Telegram Chat ID（接收通知的用户或群组 ID）              |

━━━━━━━━━━━━━━━━━━━━━━

## 部署步骤
1：fork 本项目，在actions菜单允许工作流

2：在`setting`➡`secrets and variables`➡`Actions` 里添加上方必填的secrets

3：去actions菜单手动试运行工作流,根据自己的服务到期日期自行在[renew.yml](.github/workflows/renew.yml)里调整cron运行时间


## 注意事项
* 必填变量必须要填写
* NODE_LINK支持两种写法：
  * 单节点链接：vless:// vmess:// trojan:// hysteria2:// tuic:// anytls:// socks5://
  * 订阅链接：https://...（支持 base64 节点列表 / 明文节点列表 / Clash YAML，自动 urltest 选优）
* 代理连接失败时脚本会自动回落到直连（IS_PROXY=false），不会中断续期
* **Turnstile 换出口**：登录 Turnstile 点不出 token（多半是该出口 IP 被 Cloudflare 盯上）时，脚本会通过 sing-box 的 Clash API 把出口从 urltest 自动选优切到另一个测速通过的节点，重开浏览器再登一轮（最多 2 轮）；两轮都不过才记「登录失败」，然后切回 auto。只用订阅链接（多节点）模式才有这个能力。
* **调度逻辑**：workflow 每小时触发一次，但只是空跑「门禁」——先读 `state` 分支里的 `next_attempt_at`，没到点就直接结束（不装依赖、不登录、不开浏览器）。到点才走完整流程：登录 → 读状态 → 续期 → 把下一轮的 `next_attempt_at` 写回 `state` 分支。
  * 续期成功后，`next_attempt_at` 设为新一轮的 `freeRenewalOpensAt`（+60s 余量），期间每小时只是空跑。
  * 失败时按 30 分钟 → 1h → 2h → 4h → 6h 退避，且不会退过 `freeRenewalDueAt`。
  * 想立刻跑一次完整流程，用 Actions 页面的「Run workflow」（手动 dispatch 会跳过门禁）。
  * `state` 分支只有 `renew-state.json` 一个文件，由 workflow 自动 force-push 维护，不用手改。
* 自动续期不代表可以无底线的薅羊毛,不建议多账号

## ⚠️ 免责声明
* 本程序仅供学习了解, 非盈利目的，如转载须注明来源。
* 使用本程序必循遵守部署服务器所在地、所在国家和用户所在国家的法律法规, 程序作者不对使用者任何不当行为负责。
