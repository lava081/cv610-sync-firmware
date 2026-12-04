# 提交规范

提交作者保留 `lava081 <lava081@163.com>`。标题使用 Conventional Commits 类型与中文具体结果，例如 `feat: 支持五档曝光与 RTSP 运行控制`；按改动选择 `feat`、`fix`、`docs`、`test`、`build` 或 `chore`，标题应简短、准确。

正文用简明中文说明最终变化、原因和对外行为。每段围绕一个具体改动，让未参与开发的人也能理解。

提交说明只保留长期有效的变更信息。执行进度、临时验证成绩、待办缺口、防御性说明及制品哈希放在工作记录或交付报告中。构建输入身份由制品清单保留。运行令牌、账户密码与其他私密内容不得进入提交正文或源码。

末尾保留其他真实协作者，并添加以下署名：

```text
Co-authored-by: Codex <noreply@openai.com>
```

可用 `git config commit.template .gitmessage` 启用本仓库提交模板。
