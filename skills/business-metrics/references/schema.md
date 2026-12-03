# 业务库表结构（Business Metrics Skill reference）

> 由 `scripts/build_schema.py` 从数据导出和《数据库危化数据表结构》生成，请勿手工修改。
> 码值含义见 `codes.yaml`，可查询的指标见 `metrics.yaml`。所有表通过 `org_code` 关联企业表。

## 生产装置表（`base_device_draft`）

生产装置表用于存储企业生产装置的相关信息，包含装置基本信息（如名称、型号、所在区域等）、安全管理信息、运行状态信息，以及其他相关信息（如企业编码、、审核状态、是否删除等）。

行数：2012

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `org_code` | VARCHAR(255) | 企业编码 |  |
| `danger_id` | BIGINT | 所属危险源 ID |  |
| `name` | VARCHAR(64) | 生成装置名称 |  |
| `no` | VARCHAR(64) |  |  |
| `region` | VARCHAR(100) | 所在区域 |  |
| `normal_duty_people_num` | TINYINT | 正常当班人数 |  |
| `floor_num` | TINYINT | 层数 | 0、1、2、3、5、4 |
| `area_covered` | DECIMAL(20,6) | 占地面积 |  |
| `area_covered_unit` | VARCHAR(16) | 占地面积单位 | ㎡、m2 |
| `production_date` | DATE | 投产日期 |  |
| `fire_hazard_code` | VARCHAR(16) | 火灾危险性编码 | 101313、101311、101312、101315、101314 |
| `risk_rating_code` | VARCHAR(16) | 风险等级编码 | 102311、102312、102313、102314 |
| `use_type_code` | VARCHAR(16) | 设施用途类型编码 | 103211 |
| `running_status` | TINYINT | 运行状态 0: 停用 1: 启用 | 0、1、2 |
| `rating_status` | TINYINT | 是否评估固有风险等级【0: 否，1: 是】 | 0、1 |
| `check_status` | TINYINT | 审核状态，0: 草稿 1: 提交 2: 审批通过 3 审批不通过 | 0、2、3、1 |
| `key_status` | TINYINT | 是否关键装置 | 0、1 |
| `effect` | VARCHAR(256) | 装置功能 |  |
| `auto_control` | VARCHAR(16) | 自动化控制方式 | 1、0、2、3 |
| `description` | VARCHAR(1024) | 生产工艺和存储情况介绍 |  |
| `dept_code` | VARCHAR(32) | 所属机构 |  |
| `equip_code` | VARCHAR(50) | 设备编码 省同步信息 |  |
| `ctime` | DATETIME |  |  |
| `utime` | DATETIME |  |  |
| `delete_status` | TINYINT | 是否删除 0：未删除 1：已删除 | 1、0 |
| `device_categories` | VARCHAR(16) | 装置类别 | 106111、106114、106113、106112 |
| `install_sis_status` | TINYINT | 是否装备安全仪表系统 | 0、1 |
| `station_operate_people_num` | INT | 岗位操作人数 |  |
| `special_license_people_num` | INT | 特种作业证人数 |  |
| `safe_control_measure` | VARCHAR(1024) | 安全控制措施 |  |
| `prodcell_id` | VARCHAR(255) | 生产单元区域标识 |  |

## 企业基本信息表（`base_t_enterprise_draft`）

企业基础信息数据表用于储存全市企业的核心基础信息，包括企业名称、所属地市、行政区划名归属等信息。

行数：264

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 ID |  |
| `org_code` | VARCHAR(255) | 企业编码 |  |
| `enterprise_name` | VARCHAR(200) | 企业名称 |  |
| `short_name` | VARCHAR(100) | 企业简称 |  |
| `addr` | VARCHAR(255) | 生产经营地址 |  |
| `establish_time` | DATE | 成立日期 |  |
| `business_scope` | VARCHAR(1024) | 经营范围 |  |
| `area_covered` | DECIMAL(20,6) | 占地面积 |  |
| `area_covered_unit` | VARCHAR(16) | 占地面积单位【默认平方米/㎡】 | ㎡ |
| `employee_num` | INT | 职工人数 |  |
| `registered_capital` | VARCHAR(32) | 注册资本 |  |
| `preset_data_status` | TINYINT | 是否预置数据 0：否1：是 | 0 |
| `parent_enterprise_id` | TINYINT | 父级企业id | 0 |
| `chemical_registration_number` | VARCHAR(32) | 危险品登记号 |  |
| `risk_rating_code` | VARCHAR(16) | 风险等级编码 | 102312、102311、102313、102314 |
| `enterprise_type_code` | VARCHAR(16) | 经济类型编码 | 101015、101016、101017、101011、101033、101031 |
| `environment_code` | VARCHAR(16) | 周边环境编码 | 100611、100613、100614、100612 |
| `enterprise_category_code` | VARCHAR(16) | 企业类别编码 | 100516、100511、100514、100513、03、02 |
| `enterprise_nature_code` | VARCHAR(16) | 企业性质编码，，其中编码对应企业类型如下： 100711：危化品生产 100712：危化品经营 100713：危化品使用 100714：危化品存储 100715：化工类 100716：医药类 | 100712、100711、100715、100716、100713 |
| `industry_category_code` | VARCHAR(16) | 重点监管行业编码 | 101857、101851、101850、101852、101855、101853 |
| `enterprise_size_code` | VARCHAR(16) | 企业规模编码 | 100813、100814、100812、100811 |
| `management_state_code` | VARCHAR(16) | 企业经营状态编码 | 105511、105512 |
| `industry_category_big_code` | VARCHAR(16) | 行业门类编码 |  |
| `enterprise_url` | VARCHAR(128) | 企业网址 |  |
| `district` | VARCHAR(128) | 行政区划 |  |
| `addr_business_registration` | VARCHAR(256) | 工商注册地址 |  |
| `post_code` | VARCHAR(16) | 邮政编码 |  |
| `addr_county` | VARCHAR(100) | 所在县（市、区） | 321012、321081、321084、321003、321023、321002 |
| `addr_township` | VARCHAR(100) | 所在乡镇（街道） |  |
| `addr_village` | VARCHAR(100) | 所在村（社区） |  |
| `in_park_status` | TINYINT | 是否在化工园区内0:否1:是 | 0、1 |
| `ctime` | DATETIME | 创建时间 |  |
| `utime` | DATETIME | 更新时间 |  |
| `delete_status` | TINYINT | 是否删除【0:未删除，1:已删除】 | 0、1 |
| `check_status` | TINYINT | 审核状态【0:草稿，1:提交，2:审批通过，3:审批不通过】 | 2、0、3、1 |
| `park_part` | TINYINT | 园区分区 0：东区 1：西区 | 0、1 |
| `income` | BIGINT | 收入 |  |
| `admin_sub_code` | VARCHAR(50) | 行政隶属关系 | E0604、E060502、E0603、E0699、E060602、E060503 |
| `supervise_level` | VARCHAR(50) | 监管层级 | H1103、H1102、H1104 |

## 仓库基本信息表（`base_t_warehouse_draft`）

仓库信息表存储了所有企业仓库的信息，包含仓库名称、仓库用途、所在区域、设计容量、竣工时间、是否使用等信息。

行数：348

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `danger_id` | VARCHAR(32) | 所属危险源ID 关联 base_t_danger 表主键 | 312931953248567296、704922690250604544、312931939155705856、704922716737634304、312931945233252352、312931960043339776 |
| `warehouse_no` | VARCHAR(64) | 仓库编号 |  |
| `warehouse_name` | VARCHAR(32) | 仓库名称 |  |
| `fire_hazard_code` | VARCHAR(16) | 火灾危险性编码,其中编码101311-101315分别代表甲级、乙级、丙级、丁级、戊级仓库 | 101313、101311、101312、101314、101315 |
| `region` | VARCHAR(100) | 所在区域 |  |
| `floor_num` | TINYINT | 层数 | 1、2、11 |
| `warehouse_structure_code` | VARCHAR(16) | 仓库结构 | 103511、103514、钢混结构、103512、2 |
| `area_covered` | DECIMAL(20,6) | 占地面积 |  |
| `area_covered_unit` | VARCHAR(16) | 占地面积单位 | ㎡、m3 |
| `production_date` | DATE | 投产日期 |  |
| `risk_rating_code` | VARCHAR(16) | 风险等级编码 | 102312、102311、102313、102314 |
| `use_type_code` | VARCHAR(16) | 仓库使用类型编码,其中编码105611-105614分别代表危化品、普通、存储、剧毒仓库 | 105611、105612、105613、105614 |
| `running_status` | TINYINT | 运行状态【0:停用，1:运行】 | 1、0 |
| `check_status` | TINYINT | 审核状态，0:草稿 1:提交 2:审批通过 3审批不通过 | 2、0、3、1 |
| `warehouse_area_id` | BIGINT | 所属库区 |  |
| `firewall_status` | TINYINT | 有无防火墙 | 1、0 |
| `ctime` | DATETIME | 创建时间 |  |
| `utime` | DATETIME | 更新时间 |  |
| `delete_status` | TINYINT | 是否删除 0：未删除1：已删除 | 0、1 |
| `fire_rating` | VARCHAR(16) | 耐火等级 | 2、1、3、4 |
| `equip_code` | VARCHAR(50) | 设备编码 |  |

## 企业安全生产责任承诺表（`enterprise_promise`）

企业安全生产责任承诺表用于储存企业进行安全承诺的信息，包含承诺内容、承诺时间等信息。

行数：260118

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `org_code` | VARCHAR(50) | 企业编码 |  |
| `dept_code` | VARCHAR(50) | 所属机构 |  |
| `units_num` | INT | 生产装置套数 |  |
| `run_num` | INT | 运行装置套数 |  |
| `park_num` | INT | 停产装置套数 |  |
| `process_num` | INT | 重点监管工艺种类 | 0、1、2、3、4、9 |
| `danger_num` | TINYINT | 重点监管危化品种类 | 0、1、2、3、4、6 |
| `road_work_num` | TINYINT | 断路用电数量 | 0、1、2、3、4、6 |
| `soil_work_num` | TINYINT | 动土作业数量 |  |
| `high_work_num` | TINYINT | 高处作业数量 |  |
| `electricity_work_num` | TINYINT | 临时用电作业数量 |  |
| `lifting_work_num` | TINYINT | 吊装作业数量 |  |
| `blindplate_work_num` | TINYINT | 盲板作业数量 |  |
| `fire2_work_num` | TINYINT | 二级动火作业数量 |  |
| `fire1_work_num` | TINYINT | 一级动火作业数量 |  |
| `space_work_num` | TINYINT | 受限空间作业数量 | 0、1、2、3、4、5 |
| `inspection_work_num` | TINYINT | 检维修作业数量 |  |
| `fires_work_num` | TINYINT | 特级动火作业数量 |  |
| `contractor` | TINYINT | 是否承包商作业，0非管控，1管控 | 0、1、2 |
| `trial_production` | TINYINT | 是否处于试生产期，0否，1是 | 0、1 |
| `open_parking` | TINYINT | 是否处于开停车状态，0：否开停车，1：是开车 | 0、1 |
| `is_launch` | TINYINT | 是否处于开展中，0否，1是 | 0、1 |
| `has_hazards` | TINYINT | 有无重大隐患，0否，1是 | 0、1 |
| `risk_grade` | TINYINT | 风险级别 0未填报 4低风险 3一般风险 2较大风险 1重大风险 | 4、3、0、2、1 |
| `create_date` | DATE | 承诺日期 |  |
| `update_time` | DATETIME | 承诺时间 |  |
| `promise_notice` | TEXT | 承诺公告 |  |
| `status` | TINYINT | 承诺状态 0待承诺 1已承诺 2同步省平台成功 3同步失败 | 1、2、3 |
| `backflow_num` | TINYINT | 倒灌作业数量 | 0、1、24、2、6 |
| `cleanup_num` | TINYINT | 清灌作业数量 | 0、1、20、13、6 |
| `cut_water_num` | TINYINT | 切水作业数量 | 0 |
| `change_num` | TINYINT | 变更作业数量 | 0、1、4、10、8 |
| `trial_production_num` | TINYINT | 试生产数量 | 0、1、2、4、5、3 |
| `contractor_num` | TINYINT | 承包商作业数量 |  |
| `work_number` | TINYINT | 开车装置数 | 0 |
| `not_work_number` | TINYINT | 停车装置数 | 0 |
| `overhaul_number` | TINYINT | 检维修套数 | 0、1、3、2、4、5 |
| `great_hidden_danger` | TINYINT | 昨日自查重大隐患数 | 0、1、-1、3、5、2 |
| `general_hidden_danger` | INT | 昨日自查一般隐患数 |  |
| `supervise_inspect` | TINYINT | 昨日是否有监管自查【0：否；1：是】 | 0、1 |
| `inspect_level` | TINYINT | 检查组层级【1：省；2：市；3：区县；4：园区】 | 0、1、3、4、2 |
| `inspect_person_num` | TINYINT | 检查组人数 | 0、18、2、3、4、1 |
| `inspect_great_hidden_danger` | TINYINT | 检查出重大隐患数 | 0、-2、-1、2、8、-3 |
| `inspect_general_hidden_danger` | INT | 检查出一般隐患数 |  |
| `safety_director_check_time` | DATETIME | 安全总监核实时间 |  |
| `pt_fire_number` | TINYINT | 动火作业 |  |
| `is_active` | VARCHAR(16) | 是否有效 1.有效 0.无效 | 1、0 |
| `delete_status` | TINYINT | 是否删除 0：未删除1：已删除 | 0、1 |

## 企业隐患治理表（`sys_trouble`）

企业隐患治理表用于存储企业安全生产过程中隐患治理的相关信息，包含隐患基础信息（如隐患名称、隐患等级、隐患描述等），以及其他相关信息（如企业编码、是否删除等）。

行数：10361

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `plan_records_id` | TINYINT | 隐患排查计划记录 id | -1 |
| `plan_item_id` | INT | 隐患排查计划项 ID | -1、140、6、1、7 |
| `name` | VARCHAR(1000) | 隐患名称 |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `trouble_level` | TINYINT | 隐患等级，其中 1：一般隐患 2：重大隐患 | 1、2 |
| `discovery_id` | TINYINT | 隐患发现方式 ID | 5、1、4、2、3 |
| `classify_id` | TINYINT | 隐患类型 | 16、1、15、14、2、65 |
| `gist` | VARCHAR(500) | 检查依据 |  |
| `description` | VARCHAR(1000) | 隐患描述 |  |
| `suggest` | VARCHAR(1000) | 整改建议 |  |
| `dispose` | TINYINT | 是否现场整改 0：否 1：是 | 0 |
| `discover_date` | DATE | 发现日期 |  |
| `leader` | VARCHAR(32) | 隐患负责人 ID |  |
| `dispose_status` | TINYINT | 整改状态 | 5、2、4、1、6 |
| `stage` | TINYINT | 隐患阶段 | 5、2、1、6 |
| `commit_date` | DATETIME | 提交日期 |  |
| `delete_status` | TINYINT | 是否删除 0：未删除 1：已删除 | 0、1 |
| `plan_id` | VARCHAR(32) | 隐患排查计划 id | 342518658221735936、342512722845368320、342510563114352640、342511423898779648、342514119661846528、187831524836507648 |
| `trouble_shooting_task_record_id` | BIGINT | 隐患排查任务 id |  |
| `trouble_source` | TINYINT | 隐患来源 日常排查：1; 综合性排查：2; 专业性排查：3; 季节性排查：4; 重点时段及节假日前排查：5; 事故类比排查：6; 复产复工前排查：7; 外聘专家诊断式排查：8。管控措施失效：9 其他：10 | 9、10、3、1、2、0 |
| `trouble_type` | TINYINT | 隐患类型 安全：1 工艺：2 电气：3 仪表：4 消防：5 总图：6 设备：7 其他：8 | 1、8、7、2、4、3 |
| `hazard_code` | VARCHAR(36) | 风险分析对象编码 |  |

## 动火作业（`t_dhzy`）

动火作业数据表用于存储企业开展动火作业的信息，包含作业申请时间 、作业内容、作业单位类型、计划开始时间、计划结束时间、风险预防措施、防火用品等信息。

行数：26927

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 0、1 |
| `zyzbh` | VARCHAR(128) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `zynr` | VARCHAR(200) | 作业内容 |  |
| `zywz` | VARCHAR(128) | 作业位置 |  |
| `dhzyjb` | TINYINT | 动火作业级别 1：特级2：一级3：二级 | 2、3、1 |
| `dhfs` | VARCHAR(128) | 动火方式 |  |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息。 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 1、0 |
| `sjqttszyzbh` | VARCHAR(1024) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(200) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、1、2 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 0、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `fxyfcs` | TEXT | 风险预防措施 |  |
| `fhyp` | VARCHAR(64) | 防护用品 |  |
| `jhrgw` | VARCHAR(64) | 监护人岗位 |  |

## 断路作业（`t_dlzy`）

断路作业数据表用于存储企业开展动火作业的信息，包含作业申请时间 、作业内容、作业单位类型、作业实施开始时间、作业实施结束时间、风险辨识等信息。

行数：1029

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 1、0 |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `dlyy` | VARCHAR(500) | 断路原因 |  |
| `xgdwbm` | VARCHAR(255) | 涉及相关单位（部门） |  |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息。 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `dlddsyt` | VARCHAR(64) | 断路地段示意图 附件 |  |
| `bzsj` | DATETIME | 编制时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 1、0 |
| `sjqttszyzbh` | VARCHAR(512) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(256) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、1、2 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 0、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `fxyfcs` | TEXT | 风险预防措施 | 无、1.严格执行作业票审批制度；2.对照落实作业安全措施；3.作业人员按照要求佩戴劳动防护用品。、物体打击: (1)、操作人员必须进行安全培训，按要求正确使用安全防护用品，进入作业现场不得违章指挥、违章操作;(2)、在同一垂直面上下交叉作业时，必须设置安全隔离层或安全网，并保证防砸措施有效。高处作业上下传递物件时禁止抛掷，使用溜槽或起重机械运送时，下方操作人员必须远离危险区域;　(3)、高处作业人员所使用的工具或切剥下来的废料，必须放进工具袋或采取防坠落措施，严禁到处乱放，以防掉下砸人或崩起伤人;(4)、高处作业临时使用的材料必须放置整齐稳固，且放置位置安全可靠，所有有坠落可能的物件，应先行撤除或加以固定;(5)、作业现场临边、临空及所有可能导致物件坠落的洞口都应采取防护措施;(6)、起吊重物时，所采用的索具、索绳等应符合安全规范的技术要求，不得提升悬挂不稳的重物，起吊零散物料或异形构件时必须用容器集装或钢丝绳捆绑牢固，确认无误后方可指挥起升，防止物料散落伤人;(7)、加强设备点巡检工作，及时消除设备故障，以防器具部件飞出伤人。
车辆伤害: (1)、行人与车辆必须严格遵守交通规则，不争道抢行，违章超车;(2)、厂内机动车辆，必须由厂交通安全管理部门核发号牌和行驶证，车辆必须按厂内车辆交通监理部门规定的时间接受检验，仅是限于厂内行驶。逾期未经检验的车辆，不能行驶。同时须办理厂内机动车辆驾驶证，没有厂内机动车辆驾驶证，任何人不准私自驾驶厂内机动车辆;(3)、驾驶员应及时掌握天气、道路与车辆状况，集中精力安全行驶;(4)、行人看见机动车辆或听到鸣笛声响，必须及时避让，不准明知车辆驶过来而不避让，也不准为了躲避尘土(刮风天)、泥水(雨后)，突然从路的一侧跑到另一侧;(5)、进料口上料人员，必须站在安全位置上指挥车辆上料，机动车辆没有停稳前，不准靠近车辆。冬季生产时，必须与机动车辆保持一定的安全距离，不准离车辆过近，防止路滑导致意外事故发生;(6)、行人与车辆必须遵守道口安全规定，不准抢越道口，道口堵车时。、物体打击: (1)、正确穿戴劳动防护用品、保持安全距离，规范操作。
车辆伤害: (1)、现场设置警戒区域和车辆导向标识，或设专人引导车辆。、物体打击: (1)、操作人员必须进行安全培训，按要求正确使用安全防护用品，进入作业现场不得违章指挥、违章操作;(2)、在同一垂直面上下交叉作业时，必须设置安全隔离层或安全网，并保证防砸措施有效。高处作业上下传递物件时禁止抛掷，使用溜槽或起重机械运送时，下方操作人员必须远离危险区域;　(3)、高处作业人员所使用的工具或切剥下来的废料，必须放进工具袋或采取防坠落措施，严禁到处乱放，以防掉下砸人或崩起伤人;(4)、高处作业临时使用的材料必须放置整齐稳固，且放置位置安全可靠，所有有坠落可能的物件，应先行撤除或加以固定;(5)、作业现场临边、临空及所有可能导致物件坠落的洞口都应采取防护措施;(6)、起吊重物时，所采用的索具、索绳等应符合安全规范的技术要求，不得提升悬挂不稳的重物，起吊零散物料或异形构件时必须用容器集装或钢丝绳捆绑牢固，确认无误后方可指挥起升，防止物料散落伤人;(7)、加强设备点巡检工作，及时消除设备故障，以防器具部件飞出伤人。机械伤害: (1)、在选择机械设备时，一定要选择有资质的正规厂商生产的机械设备，防护罩、保险、限位、信号等装置齐全，设备本身质量达到安全状态;(2)、专用设备必须配备专用的工具，设备设施上的安全附件有缺陷时，一定应及时处理，处理不了的要及时更换设备;(3)、加强对设备的使用、维护、保养、检查等工作，建立完善点巡检工作制，及早发现设备隐患并迅速处理，使机械设备不带病作业;(4)、以制度为切入点，规范员工操作行为，进一步完善规章制度和安全技术操作规程，杜绝违章指挥和违章操作的行为。狠抓安全生产知识和安全操作技能培训工作，提高员工的自我保护意识;(5)、积极改善员工的生产作业环境，设备的改造应充分考虑到操作空间与周围环境，必须能够保证员工安全操作的需要。、物体打击: 机械伤害: 车辆伤害: |
| `fhyp` | VARCHAR(50) | 防护用品 |  |

## 动土作业（`t_dtzy`）

动土作业信息表用于存储企业开展动土作业的信息，包含作业申请时间 、作业内容、作业单位类型、作业实施开始时间、作业实施结束时间、风险辨识等信息。

行数：5308

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 0、1 |
| `zyzbh` | VARCHAR(128) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `zynr` | VARCHAR(200) | 作业内容 |  |
| `zywz` | VARCHAR(128) | 作业位置 |  |
| `zyjt` | VARCHAR(64) | 附件id 作业简图 |  |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 0、1 |
| `sjqttszyzbh` | VARCHAR(500) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(200) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、1、2 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 1、0 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `fxyfcs` | TEXT | 风险预防措施 |  |
| `fhyp` | VARCHAR(50) | 防护用品 |  |

## 吊装作业（`t_dzzy`）

吊装作业数据表用于存储企业开展吊装作业的信息，包含作业申请时间 、作业内容、吊具名称、作业级别、作业单位类型、计划开始时间、计划结束时间、风险预防措施等信息。

行数：3197

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 0、1 |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `zynr` | VARCHAR(200) | 作业内容 |  |
| `zywz` | VARCHAR(100) | 作业位置 |  |
| `djmc` | VARCHAR(50) | 吊具名称 |  |
| `dwzl` | INT | 吊物质量（t） |  |
| `zyjb` | TINYINT | 作业级别 1：一级 2：二级 3：三级 | 3、1、2 |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 0、1 |
| `sjqttszyzbh` | VARCHAR(512) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(256) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、1、2 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 0、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `fxyfcs` | TEXT | 风险预防措施 |  |
| `fhyp` | VARCHAR(64) | 防护用品 |  |

## 高处作业（`t_gczy`）

高处作业数据表用于存储企业开展高处作业的信息，包含是否在四色图区域内、作业申请时间 、作业内容、作业高度、作业级别、作业实施开始时间、作业实施结束时间、风险辨识、风险预防措施等信息。

行数：30509

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 0、1 |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `zynr` | VARCHAR(200) | 作业内容 |  |
| `zywz` | VARCHAR(128) | 作业位置 |  |
| `zygd` | TINYINT | 作业高度（米） |  |
| `zyjb` | TINYINT | 作业级别 1：一级2：二级3：三级4：四级 | 1、2、3、4 |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 0、1 |
| `sjqttszyzbh` | VARCHAR(1024) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(512) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、1、2 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 0、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `fxyfcs` | TEXT | 风险预防措施 |  |
| `fhyp` | VARCHAR(64) | 防护用品 |  |

## 临时用电（`t_lsydzy`）

临时用电数据表用于存储企业开展临时用电作业的信息，包含是否在四色图区域内、作业申请时间、作业内容、工作电压、作业实施开始时间、作业实施结束时间、风险预防措施等信息。

行数：24945

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 0、1 |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `zynr` | VARCHAR(200) | 作业内容 |  |
| `zywz` | VARCHAR(128) | 作业位置 |  |
| `jrdYdgl` | VARCHAR(128) | 电源接入点及许可用电功率 |  |
| `sbmEdgl` | VARCHAR(128) | 用电设备名称及额定功率 |  |
| `gzdy` | VARCHAR(64) | 工作电压 |  |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 1、0 |
| `sjqttszyzbh` | VARCHAR(1024) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(256) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、1、2 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 0、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `spot_status` | TINYINT | 抽查状态 1已抽查 0未抽查 | 0、1 |
| `fxyfcs` | TEXT | 风险预防措施 |  |
| `fhyp` | VARCHAR(64) | 防护用品 |  |

## 盲板抽堵作业（`t_mbcdzy`）

盲板抽堵作业数据表存储企业开展盲板抽堵作业的信息，包含是否在四色图区域内、作业申请时间、作业内容、管道介质、管道温度、管道压力、盲板材质、盲板规格、作业单位类型、计划开始时间、计划结束时间、盲板编号等信息。

行数：6296

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 1、0 |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `zynr` | VARCHAR(200) | 作业内容 |  |
| `zywz` | VARCHAR(128) | 作业位置 |  |
| `gdjz` | VARCHAR(100) | 管道介质 |  |
| `gdwd` | VARCHAR(64) | 管道温度 |  |
| `gdyl` | VARCHAR(64) | 管道压力 |  |
| `mbcz` | VARCHAR(64) | 盲板材质 |  |
| `mbgg` | VARCHAR(64) | 盲板规格 |  |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `mbwztbh` | VARCHAR(64) | 盲板位置图编号 |  |
| `mbwzt` | VARCHAR(64) | 盲板位置图 |  |
| `bzsj` | DATETIME | 编制时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 0、1 |
| `sjqttszyzbh` | VARCHAR(500) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(256) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、2、1 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 0、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `zylb` | TINYINT | 1：堵盲板 2：抽盲板 | 1、2、0 |
| `fxyfcs` | TEXT | 风险预防措施 |  |
| `fhyp` | VARCHAR(50) | 防护用品 |  |

## 受限空间（`t_sxkjzy`）

受限空间数据表用于存储企业开展受限空间作业的信息，包含作业申请时间、作业内容、受限空间内原有介质名称、作业单位类型、作业实施开始时间、作业实施结束时间等信息。

行数：4472

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `zyid` | VARCHAR(64) | 作业ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sfsstqy` | TINYINT | 是否在四色图区域内 0：否 1：是 | 0、1 |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `sqdw` | VARCHAR(100) | 作业申请单位 |  |
| `zysqsj` | DATETIME | 作业申请时间 |  |
| `zynr` | VARCHAR(200) | 作业内容 |  |
| `zywz` | VARCHAR(100) | 作业位置 |  |
| `yyjzmc` | VARCHAR(100) | 受限空间内原有介质名称 |  |
| `zydwlx` | TINYINT | 作业单位类型 1：内部 2：第三方/承包商 | 2、1 |
| `zydwmc` | VARCHAR(100) | 作业单位名称 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 若当前作业状态尚未涉及可为空，待后续完善后上报字段信息 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `sfsjqttszy` | TINYINT | 是否涉及的其他特殊作业0：否 1：是 | 0、1 |
| `sjqttszyzbh` | VARCHAR(1024) | 涉及的其他特殊作业安全作业证编号涉及的其他特殊作业时，填写其他作业证编号。关联多个时英文逗号隔开 |  |
| `fxbs` | VARCHAR(512) | 风险辨识 |  |
| `dqzt` | TINYINT | 当前状态 1：作业前2：作业中3：作业后 | 3、1、2 |
| `create_time` | DATETIME | 创建时间 |  |
| `update_time` | DATETIME | 最后修改时间 |  |
| `delete_mark` | TINYINT | 删除标志（正常：0；已删除：1）同步的数据不可物理删除，如需删除，标志记为1 | 0、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `spot_status` | TINYINT | 抽查状态 1已抽查 0未抽查 | 0 |
| `fxyfcs` | TEXT | 风险预防措施 |  |
| `fhyp` | VARCHAR(50) | 防护用品 |  |

## 高危工艺（`v_process`）

涉及硝化、氯化、氟化、氨化、磺化、加氢、重氮化、氧化、过氧化、裂解、聚合等危险工艺的生产装置，称为较高危险工艺，简称高危工艺。

行数：46

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `process_id` | TINYINT | process主键 | 6、10、11、7、5、4 |
| `process_name` | VARCHAR(100) | 高危工艺名称 | 氧化工艺、聚合工艺、加氢工艺、氯化工艺、重氮化工艺、烷基化工艺 |
| `reaction_type_name` | VARCHAR(16) | 反应类型 | 放热反应、吸热反应 |
| `key_monitoring_unit` | VARCHAR(32) | 重点监控单元 |  |

## 危险品企业关联表（`v_sds`）

危险品关联表，包含企业关联说明等信息。

行数：696

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `sds_id` | BIGINT | sds主键 |  |
| `sds_name` | VARCHAR(100) | 危险化学品名称 |  |
| `cas_num` | VARCHAR(32) | CAS 号 |  |
| `maximum_storage` | DECIMAL(20,6) | 最大储量 |  |
| `actual_Storage` | DECIMAL(20,6) | 实际储量 |  |
| `key_supervision_status` | TINYINT | 是否重点监管危险化学品 0否 1是 | 0、1 |
| `make_poison_status` | TINYINT | 是否易制毒 0否 1是 | 0、1 |
| `hypertoxic_status` | TINYINT | 是否剧毒 0否 1是 | 0、1 |
| `explosive_status` | TINYINT | 是否易制爆 0否 1是 | 0、1 |
| `maximum_storage_unit` | VARCHAR(16) | 最大储量单位 | t、m³、m³/a |

## 特殊作业综合表（`v_work`）

八大特殊作业的相关信息的综合描述。

行数：79576

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `id` | BIGINT | 主键 |  |
| `type` | TINYINT | 作业类型，其中编码对应的作业类型如下： 1：动火作业 2：受限空间作业 3：盲板抽堵作业 4：高处作业 5：吊装作业 6：临时用电作业 7：动土作业 8：断路作业 | 4、1、6、3、2、5 |
| `zyid` | VARCHAR(64) | 作业 ID |  |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `zynr` | VARCHAR(128) | 作业内容 |  |
| `zydwlx` | TINYINT | 作业单位类型 1内部 2第三方/承包商 | 2、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `dqzt` | TINYINT | 当前状态 1作业前 2作业中 3作业后 | 3、1、2 |
| `update_time` | DATETIME | 最后修改时间 |  |
| `zysskssj` | DATETIME | 作业实施开始时间 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `zyjb` | TINYINT | 作业级别，其中编码对应的作业级别如下： 动火作业： 1：特级 2：一级 3：二级 吊装作业/高处作业： 1：一级作业 2：二级作业 3：三级作业 4：四级作业 | 2、1、3、4 |

## 特殊作业超期报警表（`v_work_warning`）

八大特殊作业在作业过程中超时等违规行为。

行数：37655

| 字段 | 类型 | 含义 | 取值示例 |
| --- | --- | --- | --- |
| `work_id` | BIGINT | 作业主键 |  |
| `work_type` | TINYINT | 作业类型 1动火 2受限空间 3盲板抽堵 4高处 5吊装 6临时用电 7动土 8断路 | 1、4、6、3、2、5 |
| `org_code` | VARCHAR(32) | 企业编码 |  |
| `zyzbh` | VARCHAR(64) | 作业证编号 |  |
| `zynr` | VARCHAR(128) | 作业内容 |  |
| `zydwlx` | TINYINT | 作业单位类型 1内部 2第三方/承包商 | 2、1 |
| `start_time` | DATETIME | 作业计划开始时间 |  |
| `end_time` | DATETIME | 作业计划结束时间 |  |
| `dqzt` | TINYINT | 当前状态 1作业前 2作业中 3作业后 | 3、2、1 |
| `zysskssj` | DATETIME | 作业实施开始时间 |  |
| `zyssjssj` | DATETIME | 作业实施结束时间 |  |
| `warning_id` | BIGINT | 报警 ID |  |
| `content` | VARCHAR(32) | 报警内容 | 实施时间超出计划时间、一级动火作业超过8小时、高处作业超过7天、临时用电超过15天、二级动火作业超过72小时、特级动火作业超过8小时 |
| `duration` | INT | 超期时长（分钟） |  |
| `handle_status` | TINYINT | 处置状态 0未处置 1已处置 | 0、1 |
| `reason` | VARCHAR(128) | 处置说明 |  |
| `handle_user` | VARCHAR(16) | 处置人 | 321010161、虹石新材料、富民氧气站、黄勇、扬州石化、陈智伟 |
| `handle_time` | DATETIME | 处置时间 |  |
| `warning_time` | DATETIME | 报警时间 |  |
