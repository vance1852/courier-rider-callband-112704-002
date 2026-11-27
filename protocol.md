# 设备资料

devices.json 是端点及设备能力，policy.json 是现场已有合同，observations.ndjson 每行是一条合成原始记录。seq 连续递增表示回放顺序，独立于实际发生时间。device 表示事件来源，kind 是类型，refs 是先前观测的序号。

回放端只在回环地址侦听。GET /devices 返回设备表。GET /observations?after=0&limit=16 返回游标之后的记录。POST /intents 以 JSON 接收 device、id 和 action。202 表示回放通道收到命令，实际设备动作以原始观测为依据。

radio 的 boot、counter 和 button 用于同一腕带的事件身份。receiver 的 zones 是可报告的站区。radio_at 是设备采样推定的站点时刻，arrived 对应入站时刻。button 有 help、cancel、selfcheck，cancel 带求助绑定的 boot 和 counter。allow 决定新发生的求助能向哪些接岗人披露区域，改授权不会扩大历史已发内容。claim 只认符合区域能力和当班范围的实际终端。contact 记录具体接岗单，与接收器报告无关。

dispatch.py 另认 desk 的 on_duty（可带 zones、hours 登记新班次）与 off_duty。同一接收器同一采样时刻的重复报告、已结束案件的缓存重发、无在办案件的旧周期取消都不生效。站区证据有观察时效（zone_ttl）和来源能力：接收器不能报告能力外的站区，接岗终端的 locate 是现场确认，取代较早的接收报告；候选站区取并集，不为发单随意选一处。取消只影响目标按键对应的在办案件：未派出即按取消结案，已派出则交人工核对且接岗人任务保留。案件只能由接岗人的 contact 结案，停岗不收回已在手的确认。
