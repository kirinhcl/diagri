// 服务器以代码加参数发来的消息的文本：msg.<family>.<code> 和 msg.<family>.<code>.action（下一步）。
// 占位符就是 W/messages.js 里有格式规则的参数名。
export default {
  "msg.alert.data_gap": "{sensor}没有可用的数据，它的阈值告警已暂停。",
  "msg.alert.data_gap.action": "检查传感器和连接；数据恢复后告警会自动恢复。",
  "msg.alert.threshold": "{sensor}{op}{value}，已持续{duration_seconds}（规则{rule}）。",
  "msg.alert.threshold.action": "去生长室看看；如果这是预期内的，就确认这条告警。",
  "msg.alert.frozen_watch": "冻结读数检查没能运行。",
  "msg.alert.frozen_watch.action": "请管理员查看服务器日志。",
  "msg.alert.stage_checks": "阶段检查没能运行。",
  "msg.alert.stage_checks.action": "请管理员查看服务器日志。",
  "msg.alert.frozen_reading": "{sensor}一直报告同一个读数{value}，没有变化。",
  "msg.alert.frozen_reading.action": "检查传感器是否卡住或脱落；如果是保护传感器，阶段可能已暂停。",
  "msg.alert.light_dark": "灯在{level}，但{sensor}自{since_at}以来最高只有{value}。",
  "msg.alert.light_dark.action":
    "检查灯有没有电（插头和它所在的插座）、调光线是否插在控制器的 LIGHT 口而不是 LIGHT2、PPFD 探头的盖子是否取下、探头是否在灯下。",
  "msg.alert.light_watch": "光照检查没能运行。",
  "msg.alert.light_watch.action": "请管理员查看服务器日志。",
  "msg.alert.task_missed": "{task_kind}任务应在{due_at}完成，现在已过期，没有记录。",
  "msg.alert.task_missed.action": "把这个任务记为已做或跳过。",
  "msg.alert.measurement_missing":
    "任务记为已做，但在{window_start}到{window_end}之间没有测量记录。",
  "msg.alert.measurement_missing.action": "按实际测量的时间补录这次测量。",
  "msg.alert.measurement_outside_window":
    "{metric}的测量时间（{measured_at}）在阶段的数据窗口之外，不会进入阶段快照。",
  "msg.alert.measurement_outside_window.action": "按正确的时间重新录入，或记一条更正。",
  "msg.alert.pump_unexpected_off": "没有在浇水时水泵却开着；水泵已关闭，插座模式已改回手动。",
  "msg.alert.pump_unexpected_off.action": "查清水泵为什么会在没浇水时开着。",
  "msg.alert.pump_unexpected_interlocked":
    "没有在浇水时水泵却开着；关泵没能确认，水泵已被锁住，系统会继续重试。",
  "msg.alert.pump_unexpected_interlocked.action": "到现场手动关掉水泵。",
  "msg.alert.pump_unexpected_failed":
    "没有在浇水时水泵却开着；关泵失败，水泵没有被锁住。",
  "msg.alert.pump_unexpected_failed.action":
    "到现场确认水泵已关；下一次读到设备状态时系统会再试。",
  "msg.alert.pump_unreadable": "读不到水泵插座的状态，水泵看门狗无法判断水泵是否开着。",
  "msg.alert.pump_unreadable.action": "检查设备连接和水泵插座；看门狗现在看不到水泵。",
  "msg.alert.pump_watchdog_step": "水泵看门狗出错，已经停止检查。",
  "msg.alert.pump_watchdog_step.action": "请自己盯着水泵，并通知管理员。",
  "msg.alert.pump_watchdog_record": "水泵看门狗没能记下这次水泵异常开启的事件。",
  "msg.alert.pump_watchdog_record.action": "请在阶段记录里手动补一条。",
  "msg.alert.backup_unconfigured": "没有指定备份目录，数据库没有备份。",
  "msg.alert.backup_unconfigured.action": "请在服务器设置里指定备份目录，然后重启服务器。",
  "msg.alert.notify_unconfigured": "没有设置邮件或 Telegram，告警发不出去。",
  "msg.alert.notify_unconfigured.action": "请在服务器设置里设置邮件或 Telegram，然后重启服务器。",
  "msg.alert.monitor_unconfigured": "没有设置外部心跳服务。",
  "msg.alert.monitor_unconfigured.action":
    "请设置外部心跳服务；没有它，主机或运行停下时不会有人知道。",
  "msg.alert.not_write_host": "这台电脑不是登记的写入主机，不会控制设备。",
  "msg.alert.not_write_host.action": "请在登记的写入主机上启动服务器。",
  "msg.alert.tick_step": "服务器定时循环里的「{step}」这一步出错了。",
  "msg.alert.tick_step.action":
    "请看服务器日志里这一步的报错；反复失败就重启服务器，并通知管理员。",
  "msg.alert.source_rewound":
    "旧的采样表现在只到第 {top_rowid} 行，比存档记录的第 {cursor} 行还靠前，新的行无法和旧的区分。",
  "msg.alert.source_rewound.action":
    "不用停下。这一版会自动把等着的读数补进存档，补齐后告警自动关闭；几分钟后还开着，就通知管理员。",
  "msg.alert.samples_waiting":
    "存档数据库被别的程序占用，新的采样数据已超过 1 分钟没能写进存档。数据没有丢，恢复后会自动补上。",
  "msg.alert.samples_waiting.action":
    "如果有人在用其他软件打开服务器上的存档文件，请先关掉。补齐后告警自动关闭；一直不关就通知管理员。",
  "msg.alert.database_locked_control":
    "另一个程序占用控制记录已超过 1 分钟。关泵和保护动作照常，其他设备操作都暂停。",
  "msg.alert.database_locked_control.action":
    "如果有人在服务器上用其他软件打开了这个文件，请关掉。一直不关就通知管理员。",
  "msg.alert.database_locked_workflow":
    "另一个程序占用实验流程记录已超过 1 分钟。关泵和保护动作照常，阶段的变化和操作员的操作记不下来。",
  "msg.alert.database_locked_workflow.action":
    "如果有人在服务器上用其他软件打开了这个文件，请关掉。一直不关就通知管理员。",
  "msg.alert.database_locked_agents":
    "另一个程序占用 AI 助手的记录已超过 1 分钟。设备控制照常，AI 助手的工作暂停，放开后自动继续。",
  "msg.alert.database_locked_agents.action":
    "如果有人在服务器上用其他软件打开了这个文件，请关掉。这期间不要重启服务：刚完成的 AI 回答的记录可能丢失。",
  "msg.alert.database_locked_compute":
    "另一个程序占用远程计算的记录已超过 1 分钟。设备控制照常；计算作业的提交和取回、AI 助手使用工具都暂停，放开后自动继续。",
  "msg.alert.database_locked_compute.action":
    "如果有人在服务器上用其他软件打开了这个文件，请关掉。一直不关就通知管理员。",
  "msg.alert.ledger_unwritable":
    "控制记录写不进去。关泵照常；保护动作只在还能留下记录时照常；其他设备操作都暂停。",
  "msg.alert.ledger_unwritable.action":
    "请管理员检查服务器的磁盘空间；空间够而告警还在，说明文件可能损坏，需要从备份恢复。",
  "msg.alert.spare_ledger_unread":
    "备用的控制记录读不出来，里面可能有没并入的记录。设备控制开着时，系统会锁住水泵并再关一次，确认关上后自动解除。",
  "msg.alert.spare_ledger_unread.action":
    "请管理员停下服务器，留好数据文件夹里 control_late 开头的文件，把它们移开，再启动。",
  "msg.alert.action_archive_waiting":
    "有 {count} 条设备动作记录没能及时写进存档。设备控制不受影响，系统会自动补写。",
  "msg.alert.action_archive_waiting.action":
    "补齐后告警自动关闭。如果一直不关，请检查服务器的磁盘空间，并通知管理员。",
  "msg.alert.action_archive_refused":
    "存档拒收了 {count} 条设备动作记录。设备控制不受影响，但研究数据里缺这几条。",
  "msg.alert.action_archive_refused.action":
    "请把技术详情发给管理员。修好并重启服务后会自动补写。",
  "msg.alert.intervention_mirror": "有一次人工干预没能复制到存档。",
  "msg.alert.intervention_mirror.action":
    "请告诉管理员；如果服务器日志显示这次干预丢失了，请重新录入。",
  "msg.alert.stage_waiting": "阶段因为「{event}」自己停下了（{state}）。",
  "msg.alert.stage_waiting.action": "请打开阶段页，按显示的原因处理，然后继续运行这个阶段。",
  "msg.alert.write_refused": "阶段的写入被拒绝：{refusal}。通道：{channel}。",
  "msg.alert.write_refused.action": "请排除这个原因（例如打开设备控制并重启服务）；该通道再次写入成功后告警会自动关闭。启动时针对所有通道产生的那条告警，在设备控制打开后的下一次启动时关闭。",
  "msg.alert.write_refused.unsettled": "一个通道的养护和空闲写入被暂停：{refusal}。通道：{channel}。",
  "msg.alert.write_refused.unsettled.action": "请核对这个通道上的设备。结果未知的写入要通过回读（阶段继续、启动、被接管或恢复检查时）或现场核对确定下来；该通道上不再有结果未知的写入后，暂停的写入继续，告警随之关闭。",
  "msg.alert.safety_below_minimum": "已批准的安全规则把档位设在控制器不保持的范围：{names}。{channel}只从{min}起运行，所以这些保护写入会被拒绝。",
  "msg.alert.safety_below_minimum.action": "批准一套规则档位为 0（关）或不低于{min}的安全设置；它生效后告警会自动关闭。",
  "msg.alert.auto_resume_pending": "阶段因断网、读数过期或重启而暂停；设备连续可达 {window_seconds} 后会自动恢复。",
  "msg.alert.auto_resume_pending.action": "如果要让它保持暂停，请在阶段页点“人工接管”。",
  "msg.alert.auto_resume_blocked": "阶段因断网、读数过期或重启而暂停；在满足这一条件之前不会自动恢复：{condition}。",
  "msg.alert.auto_resume_blocked.action": "请在本机配置里打开它并重启服务；或者在阶段页手动恢复阶段或人工接管。",
  "msg.alert.auto_resumed": "设备恢复可达后，阶段已自动恢复运行。缺口：{gap_seconds}。改回运行单的通道：{channels}。",
  "msg.alert.auto_resumed.action": "无需处理；阶段历史里列出了改回的内容。",
  "msg.alert.auto_resume_expired": "阶段在最长等待时间内没能自动恢复。最后一次不满足的条件：{condition}。",
  "msg.alert.auto_resume_expired.action": "请打开阶段页，处理这个条件，然后恢复阶段或人工接管。",
  "msg.alert.auto_irrigation_missed": "一次自动浇水（{due_at} 到期）没能在两小时内执行。{not_run_reason}",
  "msg.alert.auto_irrigation_missed.action": "如果植物需要水，请人工浇水；允许补做时，也可以在阶段的任务列表里启动它。然后处理这个条件。",
  "msg.alert.task_deadline": "有一个研究任务过了截止时间，需要处理。",
  "msg.alert.task_deadline.action": "请打开项目里的这个任务，处理完或者关闭它。",
  "msg.alert.device_test_restore_failed": "设备测试没能恢复原来的设置：{channel}。",
  "msg.alert.device_test_restore_failed.action": "请到现场检查设备，然后在「温室」页重试还原，或确认已在现场处理。",
  "msg.alert.run_health": "这次运行的健康检查没有通过：{failures}。",
  "msg.alert.run_health.action": "请修好列出的这几项；修好前，这次运行的数据不可信。",
  "msg.alert.external_monitor": "外部的{signal}心跳没能送出去。",
  "msg.alert.external_monitor.action": "请检查这台电脑的网络和心跳服务。",
  "msg.alert.backup": "最近一次数据库备份失败了。",
  "msg.alert.backup.action": "请检查磁盘空间和备份目录；服务器稍后会自动重试。",
  "msg.alert.agent_task_failed": "{role}的一个任务没能运行。",
  "msg.alert.agent_task_failed.action": "请打开任务，在技术详情里看报错，然后重试或关闭它。",
  "msg.alert.agent_task_attention": "{role}的一个任务停下了，需要处理。",
  "msg.alert.agent_task_attention.action": "请打开任务，回答它或者关闭它。",
  "msg.alert.audit_task_failed": "一次阶段监察没能运行。",
  "msg.alert.audit_task_failed.action": "监察只是提醒；可以重试，也可以忽略。",
  "msg.alert.audit_task_attention": "一次阶段监察停下了，需要处理。",
  "msg.alert.audit_task_attention.action": "监察只是提醒；可以回答、重试，也可以忽略。",
  "msg.alert.audit_schedule": "服务器没能安排监察。",
  "msg.alert.audit_schedule.action": "请管理员处理；修好前不会安排监察。",
  "msg.alert.model_client": "AI 助手没能启动。",
  "msg.alert.model_client.action": "请检查服务器上的模型密钥和软件包；修好前 AI 助手都不工作。",
  "msg.alert.audit_finding": "监察 Agent 对这个阶段有一条备注。",
  "msg.alert.audit_finding.action": "请读备注，决定这个阶段要不要改，再把这条告警标为已读。",
  "msg.finding.device_owned_write":
    "{source_kind}{source}要写{channel}，但这份运行单里{channel}由设备自己控制。",
  "msg.finding.device_owned_write.action":
    "让主机控制{channel}，或者删掉这条动作。",
  "msg.finding.pump_action":
    "{source_kind}{source}会自动开泵，自动步骤不允许这样做。",
  "msg.finding.pump_action.action":
    "删掉自动开泵的步骤，改成写明秒数的人工浇水任务，由现场的人在阶段页启动。",
  "msg.finding.level_range":
    "{source_kind}{source}把{channel}设为{level}，超出设备接受的范围（{min}到{max}）。",
  "msg.finding.level_range.action":
    "改成这个范围内的档位。",
  "msg.finding.level_below_minimum":
    "{source_kind}{source}把{channel}设为{level}，但控制器只从{min}起运行它：实际会以{min}运行，阶段会暂停。",
  "msg.finding.level_below_minimum.action":
    "改成 0（关）或{min}到{max}之间的档位。",
  "msg.finding.pump_device_owned":
    "运行单把水泵留给设备的定时器，或者没写水泵，但水泵必须由主机控制。",
  "msg.finding.pump_device_owned.action":
    "在运行单里把水泵规划为主机控制。",
  "msg.finding.irrigation_too_long":
    "{at_local}的浇水计划让水泵运行{seconds}，但这台设备一次最多运行{max_seconds}，到时会被拒绝。",
  "msg.finding.irrigation_too_long.action":
    "改成不超过{max_seconds}，或分成不同时间的几次浇水任务。",
  "msg.finding.unknown_sensor":
    "规则{rule}用了{sensor}，设备不报告这个传感器。",
  "msg.finding.unknown_sensor.action":
    "选一个设备会报告的传感器。",
  "msg.finding.unit_mismatch":
    "规则{rule}读{sensor}用的单位是{rule_unit}，设备报告的是{device_unit}。",
  "msg.finding.unit_mismatch.action":
    "把规则改成设备的单位。",
  "msg.finding.humidity_exhaust_only":
    "湿度规则{rule}动了排风以外的通道。",
  "msg.finding.humidity_exhaust_only.action":
    "湿度规则只能动排风，请改掉它的通道。",
  "msg.finding.rule_conflict":
    "规则{rule_a}和{rule_b}在同一优先级（{priority}）下把{channel}设成了不同档位。",
  "msg.finding.rule_conflict.action":
    "调整其中一条规则的优先级或档位。",
  "msg.finding.safety_conflict":
    "规则{rule}可能把{channel}设为{level}，而保护规则{protection}会设为{protection_level}。",
  "msg.finding.safety_conflict.action":
    "改档位，让它不和保护规则冲突。",
  "msg.finding.safety_conflict.release":
    "规则{rule}恢复时会把{channel}设为{level}，而这时保护规则{protection}可能仍要设为{protection_level}。",
  "msg.finding.safety_conflict.release.action":
    "改恢复时的档位，或改恢复条件，让它和保护规则的触发条件不会同时成立。",
  "msg.finding.sampling.validity":
    "规则{rule}：读数的有效期是{validity_seconds}，短于采样间隔{interval_seconds}。",
  "msg.finding.sampling.validity.action":
    "让有效期长于采样间隔。",
  "msg.finding.sampling.interval":
    "采样间隔是{interval_seconds}，不大于 0。",
  "msg.finding.sampling.interval.action":
    "把采样间隔设成大于 0。",
  "msg.finding.sampling.max_gap":
    "最长允许的空档（{max_gap_seconds}）短于采样间隔。",
  "msg.finding.sampling.max_gap.action":
    "让最长空档不短于采样间隔。",
  "msg.finding.duration.rule":
    "规则{rule}的持续时长是{duration_seconds}，最短切换间隔是{min_switch_seconds}，这样行不通。",
  "msg.finding.duration.rule.action":
    "持续时长要大于 0，切换间隔不能为负。",
  "msg.finding.duration.protection":
    "保护规则{protection}的持续时长是{duration_seconds}，不大于 0。",
  "msg.finding.duration.protection.action":
    "填一个大于 0 的持续时长。",
  "msg.finding.duration.run":
    "运行时长是{duration_seconds}，不大于 0。",
  "msg.finding.duration.run.action":
    "填一个大于 0 的运行时长。",
  "msg.finding.wait":
    "最长等待是{max_wait_seconds}，不大于 0。",
  "msg.finding.wait.action":
    "填一个大于 0 的最长等待。",
  "msg.finding.missing_tolerance":
    "没有写明{channel}能容忍多久失去主机控制。",
  "msg.finding.missing_tolerance.action":
    "写明{channel}能容忍的缺失时长。",
  "msg.finding.manual_task":
    "每天{at_local}要有人到场，做一次{task_kind}任务。",
  "msg.finding.manual_task.action":
    "确保那个时间有人在场。",
  "msg.finding.manual_task.irrigation":
    "每天{at_local}要有人到场，启动一次{seconds}的浇水。",
  "msg.finding.manual_task.irrigation.action":
    "确保那个时间有人在场，在阶段页启动它。",
  "msg.finding.manual_task.automatic_irrigation":
    "每天{at_local}由主机自己启动一次{seconds}的浇水（本机配置里要打开自动浇水）。",
  "msg.finding.manual_task.automatic_irrigation.action":
    "确认本机已打开自动浇水，并确认无人在场时启动这次浇水是安全的。",
  "msg.finding.no_evidence":
    "{source_kind}{source}没有证据卡，也没有用户输入作依据。",
  "msg.finding.no_evidence.action":
    "为这一步附上证据卡。",
  "msg.finding.unverified_source":
    "{source_kind}{source}依据的证据卡还没有核验。",
  "msg.finding.unverified_source.action":
    "先核验这张证据卡。",
  "msg.finding.uncalibrated":
    "{source_kind}{source}依据的证据卡，其测量没有校准。",
  "msg.finding.uncalibrated.action":
    "先校准这张证据卡依据的测量。",
  "msg.finding.superseded_source":
    "{source_kind}{source}引用的证据卡已被新卡取代。",
  "msg.finding.superseded_source.action":
    "{replacement_validity}",
  "msg.finding.retracted_source":
    "{source_kind}{source}引用的证据卡已被撤销：{reason}",
  "msg.finding.retracted_source.action":
    "改引用其他证据卡，或去掉这条引用。",
  "msg.finding.dependency_invalid_source":
    "{source_kind}{source}引用的证据卡所依据的数据已经失效。",
  "msg.finding.dependency_invalid_source.action":
    "改引用其他证据卡，或在有效数据上重做这一轮。",
  "msg.finding.contested_source":
    "{source_kind}{source}引用的证据卡与其他卡相矛盾。",
  "msg.finding.contested_source.action":
    "先核对相互矛盾的证据卡再采用。",
  "msg.finding.pending_relation":
    "{source_kind}{source}引用的证据卡还有待审核的关系。",
  "msg.finding.pending_relation.action":
    "先审核这些关系。",
  "msg.finding.variable_mismatch":
    "{source_kind}{source}读取的是{rule_variable}，而它的证据卡讲的是{card_variable}。",
  "msg.finding.variable_mismatch.action":
    "改引用讲同一变量的证据卡。",
  "msg.finding.evidence_unit_mismatch":
    "{source_kind}{source}用的单位是{rule_unit}，而它的证据卡用{card_unit}。",
  "msg.finding.evidence_unit_mismatch.action":
    "换算其中一个，或改引用同单位的证据卡。",
  "msg.finding.crop_mismatch":
    "{source_kind}{source}引用的证据卡针对作物{card_taxon}，而协议种的是{protocol_taxon}。",
  "msg.finding.crop_mismatch.action":
    "改引用针对协议作物的证据卡。",
  "msg.finding.uncataloged_card":
    "{source_kind}{source}引用的证据卡有数值但没有目录变量，无法核对单位。",
  "msg.finding.uncataloged_card.action":
    "证据卡不能修改：请录一张写明目录变量的新卡，并记录它取代这张卡。",
  "msg.finding.exploratory_finding":
    "{source_kind}{source}引用的证据卡来自标为{label}的轮次，不是确认性的。",
  "msg.finding.exploratory_finding.action":
    "只把它当作线索，不当作已确认的结果。",
  "msg.finding.unknown_treatment":
    "分配里用了协议没有定义的处理：{treatments}。",
  "msg.finding.unknown_treatment.action":
    "只用协议里有的处理。",
  "msg.finding.missing_control.undefined":
    "对照{control}不是协议里定义的处理。",
  "msg.finding.missing_control.undefined.action":
    "在协议里定义对照。",
  "msg.finding.missing_control.unallocated":
    "对照{control}从未被分进任何区组。",
  "msg.finding.missing_control.unallocated.action":
    "把对照分进区组。",
  "msg.finding.no_replication":
    "这些处理做的轮数不足两轮：{treatments}。",
  "msg.finding.no_replication.action":
    "每个处理至少做两轮；同一轮里多加帐篷不算重复。",
  "msg.finding.unbalanced_block":
    "区组{block}里各处理出现的次数不一样。",
  "msg.finding.unbalanced_block.action":
    "让这个区组里每个处理各出现一次。",
  "msg.finding.confounded_with_time":
    "每个处理各占一段连续的轮次，处理和时间无法区分。",
  "msg.finding.confounded_with_time.action":
    "每一段轮次里都要混合不同处理。",
  "msg.finding.seed_mismatch.unreproducible":
    "记录的随机种子无法复现分配。",
  "msg.finding.seed_mismatch.unreproducible.action":
    "请重新生成分配。",
  "msg.finding.seed_mismatch.differs":
    "分配和记录的随机种子给出的不同。",
  "msg.finding.seed_mismatch.differs.action":
    "请用种子重新生成分配。",
  "msg.finding.treatment_not_applied":
    "第{round}轮分到的处理是{treatment}，但运行单没有实现它：{problems}。",
  "msg.finding.treatment_not_applied.action":
    "为处理的每个档位加上定时动作。",
  "msg.finding.treatment_not_applied.none":
    "运行单没有实现协议里的任何一个处理（{treatments}）。",
  "msg.finding.treatment_not_applied.none.action":
    "为这一轮需要的处理的每个档位加上定时动作。",
  "msg.finding.measurement_task_missing":
    "协议要人工记录{variables}，但运行单里没有测量任务，所以这一阶段不会记录它的数值。",
  "msg.finding.measurement_task_missing.action":
    "在协议测量它的时间加一个测量任务；拍照任务不记录数值。",
  "msg.receipt.not_sent": "指令没有发出去，设备没有变化。",
  "msg.receipt.not_sent.action": "检查连接后重试。",
  "msg.receipt.device_rejected": "设备拒收了指令，设备没有变化。",
  "msg.receipt.device_rejected.action": "检查设备后重试。",
  "msg.receipt.no_receipt": "没有收到设备的回执，结果不明。",
  "msg.receipt.no_receipt.action": "到现场核对设备，并记一次现场检查。",
  "msg.receipt.link_broke": "发送指令时连接断了，结果不明。",
  "msg.receipt.link_broke.action": "到现场核对设备，并记一次现场检查。",
  "msg.receipt.readback_level": "读回的{channel}档位不是{expected}。",
  "msg.receipt.readback_level.action": "到现场核对设备。",
  "msg.receipt.readback_unavailable": "读不回设备的状态，结果不明。",
  "msg.receipt.readback_unavailable.action": "到现场核对设备。",
  "msg.receipt.readback_mode": "指令发出后，插座的模式是 {mode}，不是手动模式。",
  "msg.receipt.readback_mode.action": "到现场核对设备。",
  "msg.receipt.partial_write": "{channel}：命令只执行了一半，调光和电源插座可能不一致。",
  "msg.receipt.partial_write.action": "到现场核对灯和它的插座。",
  "msg.receipt.void_recovery_changed": "恢复编号变了，指令已作废，没有执行。",
  "msg.receipt.void_recovery_changed.action": "需要的话重新提交。",
  "msg.receipt.void_handover": "控制权交接了，指令已作废，没有执行。",
  "msg.receipt.void_handover.action": "需要的话重新提交。",
  "msg.receipt.void_restart": "指令发出前服务器停了，没有执行。",
  "msg.receipt.void_restart.action": "需要的话重新提交。",
  "msg.receipt.void_superseded": "{channel}上的安全保护写入取代了这条指令，它没有执行。",
  "msg.receipt.void_superseded.action": "确认保护写入后{channel}的状态符合需要；需要的话重新提交。",
  "msg.receipt.void_cycle_ended": "水泵打开之前浇水就结束了，所以水泵没有运行。",
  "msg.receipt.void_cycle_ended.action": "植物还需要水的话，重新开始浇水。",
  "msg.receipt.void_denied": "指令被拒绝，没有执行。",
  "msg.receipt.void_denied.action": "拒绝的原因见技术详情。",
  "msg.receipt.internal_error": "写入时服务器内部出错，结果不明。",
  "msg.receipt.internal_error.action": "到现场核对设备，并通知管理员。",
  "msg.receipt.lost_receipt": "回执存下之前服务器停了，结果不明。",
  "msg.receipt.lost_receipt.action": "到现场核对设备。",
  "msg.receipt.pump_off_unconfirmed": "没有确认水泵已关。",
  "msg.receipt.pump_off_unconfirmed.action": "到现场手动关掉水泵。",
  "msg.receipt.settled_applied": "读回确认{channel}已在{level}，指令已生效。",
  "msg.receipt.settled_not_applied":
    "读回发现{channel}在{level}，模式是 {mode}，指令没有生效。",
  "msg.receipt.settled_not_applied.action": "需要的话重新提交。",
  "msg.receipt.outlet_settled_applied": "读回确认电源插座 O{outlet} 已按要求开关，指令已生效。",
  "msg.receipt.outlet_settled_not_applied": "读回发现电源插座 O{outlet} 没有按要求开关，指令没有生效。",
  "msg.receipt.outlet_settled_not_applied.action": "检查一下这个插座，需要的话再开关一次。",
  "msg.task_end.handover": "控制权交接了，浇水提前结束。",
  "msg.task_end.protection_write": "安全保护接管了{channel}，浇水提前结束。",
  "msg.task_end.protection_write.action": "查一下保护为什么动作。",
  "msg.task_end.pump_off_interlock": "联锁关了水泵，浇水提前结束。",
  "msg.task_end.pump_off_interlock.action": "查一下联锁为什么动作。",
  "msg.task_end.pump_off_watchdog": "水泵看门狗关了水泵，浇水提前结束。",
  "msg.task_end.pump_off_watchdog.action": "查一下看门狗为什么动作。",
  "msg.task_end.pump_off_command": "一条关闭水泵的指令让浇水提前结束了。",
  "msg.task_end.edge_pump_off": "边缘设备与服务器断开时，于 {off_at}（边缘设备的时钟）关了水泵，浇水提前结束。",
  "msg.task_end.edge_pump_off.action": "检查到边缘设备的连接；植物需要的话手动补浇。",
  "msg.task_end.pump_off_unconfirmed": "没有确认水泵已关，水泵可能还开着；联锁已锁住水泵。",
  "msg.task_end.pump_off_unconfirmed.action": "到现场手动关泵。",
  "msg.task_end.not_confirmed": "浇水没有确认完成（结果：{action_state}）。",
  "msg.task_end.not_confirmed.action": "到现场核对是否浇过水。",
  "msg.task_end.serve_stopping": "服务器正在停止，浇水提前结束，水泵已关。",
  "msg.task_end.serve_stopping.action": "服务器重新运行后，植物需要的话再浇一次。",
  "msg.task_end.request_cancelled": "发起浇水的请求被取消了，浇水提前结束，水泵已关。",
  "msg.task_end.request_cancelled.action": "植物还需要水的话，重新开始浇水。",
  "msg.task_end.other": "浇水提前结束。",
  "msg.task_end.other.action": "需要的话到现场核对。",
  "msg.compute_stuck.reconcile_wait": "集群还没有确认这次计算是否提交成功，已等了{age_seconds}，仍在核对。",
  "msg.compute_stuck.reconcile_wait.action": "可以再等一等；确定不会有结果时再结算。",
  "msg.compute_stuck.not_refreshed": "这次计算已有{age_seconds}没有刷新。",
  "msg.compute_stuck.not_refreshed.action": "在集群上查清这个任务；它已经不在了的话，先从它的目录里取走需要的结果，再了结它。",
  "msg.compute_stuck.not_fetched": "计算已经结束，但它的文件已有{age_seconds}没有取回。",
  "msg.compute_stuck.not_fetched.action": "大文件可能还在传输；否则让研究员按尝试编号重新取回。不需要了就点这一行的“了结”（失败的任务是“再清理一次”），两者都会删除集群上的文件。",
  "msg.compute_stuck.error": "这次计算出错了（具体错误见下一行）。",
  "msg.compute_error.submit_rejected": "集群拒绝了提交。",
  "msg.compute_error.submit_rejected.action": "检查任务设置后重试。",
  "msg.compute_error.submit_failed": "提交时出错，集群上可能有、也可能没有这个任务。",
  "msg.compute_error.submit_failed.action": "稍后重试。",
  "msg.compute_error.orphan_not_cancelled": "集群上还有一个没能取消的任务。",
  "msg.compute_error.orphan_not_cancelled.action": "请管理员对它再清理一次，这样会同时再取消一次任务。",
  "msg.compute_error.late_cancelled": "迟到的远端任务已取消。",
  "msg.compute_error.backend_error": "和集群通信出错。",
  "msg.compute_error.backend_error.action": "稍后重试取回。",
  "msg.compute_error.cancelled_no_job": "已取消；集群上没有找到这个任务。",
  "msg.compute_error.cancel_unknown": "已请求取消，但集群上这个任务的状态不明。",
  "msg.compute_error.cancel_unknown.action":
    "在集群上查清这个任务是否还在运行，取走需要的文件，再对它清理一次；清理会删除它在集群上的目录。",
  "msg.compute_error.outcome_unknown":
    "集群的任务列表里没有这个任务。它可能运行过，也可能还在运行；预留的额度继续占用，集群上的文件都保留着。",
  "msg.compute_error.outcome_unknown.action":
    "在集群上查清这个任务，取走需要的结果，再了结它；了结会删除它在集群上的目录。",
  "msg.compute_error.cancel_failed": "取消集群上的任务失败了。",
  "msg.compute_error.cancel_failed.action": "对它再清理一次。",
  "msg.compute_error.cleanup_failed": "清理集群上的文件失败了。",
  "msg.compute_error.cleanup_failed.action": "对它再清理一次。",
  "msg.compute_error.settled_by_operator": "已由操作员结算。",
  "msg.compute_error.output_limit": "输出超过了上限（{bytes}，上限 {limit}）。",
  "msg.compute_error.output_limit.action": "结算它；按未知用量计费。",
  "msg.compute_error.too_many_files": "输出文件太多（{file_count} 个，上限 {limit_count} 个）。",
  "msg.compute_error.too_many_files.action": "结算它；按未知用量计费。",
  "msg.compute_error.artifact_missing": "输出文件{name}缺失，或不在输出目录里。",
  "msg.compute_error.artifact_missing.action": "结算后重新提交。",
  "msg.compute_error.artifact_mismatch": "输出文件{name}的校验值对不上。",
  "msg.compute_error.artifact_mismatch.action": "结算后重新提交。",
  "msg.compute_error.no_artifacts": "没有取回任何输出文件。",
  "msg.compute_error.no_artifacts.action": "结算后重新提交。",
  "msg.chat_end.denied": "某一步被拒绝了，任务没有做完。",
  "msg.chat_end.denied.action": "原因见技术详情。",
  "msg.chat_end.model_unavailable": "模型连不上，任务没有做完。",
  "msg.chat_end.model_unavailable.action": "检查密钥和预算后再问一次。",
  "msg.chat_end.model_stopped": "模型没做完就停了。",
  "msg.chat_end.model_stopped.action": "把问题说短一点再问一次。",
  "msg.chat_end.undelivered": "{role}没有交出成果。",
  "msg.chat_end.undelivered.action": "再问一次，或者自己做这一步。",
  "msg.chat_end.run_finished": "任务做完了。",
  "msg.estimate.too_few_blocks": "完整区组不足 {min_blocks} 个（目前 {blocks} 个），无法估计处理效应。",
  "msg.estimate.too_few_blocks.action": "再跑几轮，让每个处理至少有 {min_blocks} 个完整区组。",
  "msg.estimate.sampled_p": "p 值是基于 {blocks} 个区组、用 {flips} 次随机翻转符号近似得到的。",
};
