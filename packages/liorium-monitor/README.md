# liorium-monitor

单 Agent 的调试控制台：在 Gateway 下同时提供一个 realm 与一个前端。

- **Events**：订阅 `handle.events()` 的全部 14 类帧，回合视图用
  [`liorium-msg-render`](../liorium-msg-render) 增量渲染；另有原始 JSON 帧视图。
- **Tools**：列原始工具与 schema，后台 job 调用；Monitor 作为受信 realm 可调用 `execute`（桥内回调仍禁止递归）。
- **Inbox**：查看 Agent 的 IMMEDIATE / MAJOR / BATCHED / ENVIRONMENT 四个 bucket 与全部 pending 条目。
- **System Prompt**：查看完整 system prompt，按 prompt 文件 / realm 片段 / 内置段分色展示。
- **VFS**：目录树、文本编辑（CodeMirror 6）、图片/二进制下载、新建、递归删除、glob 查找；
  不提供重命名（VFS 没有该原语）。
- **Stream**：实时 watch / 离线 process 总览；拼图、代表帧与逐帧原图、按片段长度铺开的
  时间轴、ASR 槽位与声学指标、delivery 生命周期事件、manifest / summary。先取轻量时间轴，
  再按需读单个 segment metadata；图片一次只取当前视图，切换片段/视图即释放。只读读取
  `stream://` 投影，不触发 watch / unwatch / process。
- **Harness**：Overview / Realms / Usage / Mounts / CacheEpoch；Realm 与 Frontend 均支持
  点击进入二级详情（配置、工具、挂载、钩子、运行时详情）。

## 装配

```jsonc
{
  "realms": [
    { "id": "monitor", "source": "liorium.monitor:MonitorRealm" }
  ],
  "frontends": [
    {
      "id": "monitor",
      "source": "liorium.monitor:MonitorFrontend",
      "config": {
        "http_prefix": "/monitor/${conversation}",
        "realm_id": "monitor",
        "token": ""
      }
    }
  ]
}
```

`token` 为空时启动期生成随机 token，并打日志给出带 token 的页面 URL。页面路径形如
`/f/monitor/<conversation>/?token=...`。token 也支持 cookie / Bearer / query 三种来源；
Origin 默认要求同源。

## 构建

```bash
npm run build -w liorium-monitor-web
rm -rf packages/liorium-monitor/src/liorium/monitor/web
cp -r packages/liorium-monitor/web/dist \
      packages/liorium-monitor/src/liorium/monitor/web
```

开发时也可设置 `LIORIUM_MONITOR_WEB_DIST` 指向 `web/dist`，无需复制。
