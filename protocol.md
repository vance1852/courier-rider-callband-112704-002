# 设备资料

devices.json 是端点及设备能力，policy.json 是现场已有合同，observations.ndjson 每行是一条合成原始记录。seq 连续递增表示回放顺序，独立于实际发生时间。device 表示事件来源，kind 是类型，refs 是先前观测的序号。

回放端只在回环地址侦听。GET /devices 返回设备表。GET /observations?after=0&limit=16 返回游标之后的记录。POST /intents 以 JSON 接收 device、id 和 action。202 表示回放通道收到命令，实际设备动作以原始观测为依据。

radio 的 boot、counter 和 button 用于同一腕带的事件身份。receiver 的 zones 是可报告的站区。radio_at 是设备采样推定的站点时刻，arrived 对应入站时刻。button 有 help、cancel、selfcheck，cancel 带求助绑定的 boot 和 counter。allow 决定新发生的求助能向哪些接岗人披露区域，改授权不会扩大历史已发内容。claim 只认符合区域能力和当班范围的实际终端。contact 记录具体接岗单，与接收器报告无关。
