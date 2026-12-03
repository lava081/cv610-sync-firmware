# 提交规范

提交作者保留 `lava081 <lava081@163.com>`。标题使用 Conventional Commits 类型与中文具体结果，例如 `feat: 支持五档曝光与 RTSP 运行控制`；按改动选择 `feat`、`fix`、`docs`、`test`、`build` 或 `chore`，标题应简短、准确。

正文使用中文多段叙述。先说明最终改动、行为与理由，再写实际执行的验证、可复现命令及证据路径。明确尚未执行的实机、测量或长期稳定性验证边界；候选产物不得写成已安装或已验证。

只有实际生成且与改动相关的制品才记录大小、SHA256、Build ID 与证据路径。保留原构建输入身份；历史提交信息重写后的新 SHA 不得替换旧制品记录中的构建输入 SHA。运行令牌、账户密码与其他私密内容不得进入提交正文或源码。

末尾保留其他真实协作者，并添加以下署名：

```text
Co-authored-by: Codex <noreply@openai.com>
```

可用 `git config commit.template .gitmessage` 启用本仓库提交模板。
