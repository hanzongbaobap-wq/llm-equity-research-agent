# -*- coding: utf-8 -*-
"""板块缠论结构共享服务（2026-09-21 宝哥要求：选出的股配对应板块缠论结构）。

从 user_pool_scan.py 抽出（原 2026-09-18 版本），供 day池扫描 + 高白策略共用。
核心：板块名 → ETF 映射 → 拉 ETF 日K → 缠论分析 → 摘要字符串。
带结果缓存（同板块同日内重复调用不再拉数/算缠论）。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Optional


# 业务/主营细分词 → 板块ETF（2026-09-28 宝哥令：任意股票都要能找到板块ETF。
# specgpext 主营描述是细颗粒词——"聚醚""冲压零部件""硅基OLED微显示屏"等，
# 主流行业词表命中不了，这里补业务层词条；顺序=特异优先）
_BIZ_KEYWORD_ETF = [
    # 医药医疗
    ("药品", "sh512170"), ("制剂", "sh512170"), ("IVD", "sh512170"), ("疫苗", "sh512170"),
    ("生物制品", "sh512170"), ("药物", "sh512170"), ("原料药", "sh512170"), ("中药", "sh512170"),
    # 化工（含细分材料）
    ("聚醚", "sz159981"), ("树脂", "sz159981"), ("涂料", "sz159981"), ("油墨", "sz159981"),
    ("化学", "sz159981"), ("助剂", "sz159981"), ("添加剂", "sz159981"), ("HIPS", "sz159981"),
    ("复合肥", "sz159981"), ("有机硅", "sz159981"), ("橡胶", "sz159981"),
    # 汽车零部件
    ("冲压", "sz159755"), ("零部件", "sz159755"), ("座椅", "sz159755"), ("车灯", "sz159755"),
    ("内饰", "sz159755"), ("轮胎", "sz159755"),
    # 机械装备
    ("发动机", "sh512710"), ("液压", "sh512710"), ("机床", "sh512710"), ("减速器", "sh512710"),
    ("轴承", "sh512710"), ("锻件", "sh512710"), ("模具", "sh512710"),
    # 家电
    ("制冰机", "sz159996"), ("厨电", "sz159996"), ("冰洗", "sz159996"), ("小家电", "sz159996"),
    # 电子/半导体/显示
    ("OLED", "sh588200"), ("显示屏", "sh588200"), ("显示器件", "sh588200"), ("微电子", "sh588200"),
    ("封装", "sh588200"), ("晶圆", "sh588200"), ("硅片", "sh588200"), ("PCB", "sh588200"),
    ("连接器", "sh588200"), ("传感器", "sh588200"), ("光电", "sh588200"), ("半导体", "sh588200"),
    # 能源/公用
    ("天然气", "sz159611"), ("燃气", "sz159611"), ("电力", "sz159611"), ("热力", "sz159611"),
    ("水务", "sz159611"), ("光伏", "sh515790"), ("风电", "sz159611"), ("储能", "sz159611"),
    # 通信
    ("光模块", "sh515880"), ("光纤", "sh515880"), ("基站", "sh515880"), ("通信", "sh515880"),
    # 软件/信息化
    ("软件", "sz159363"), ("信息", "sz159363"), ("数据", "sz159363"), ("系统集成", "sz159363"),
    ("智慧", "sz159363"), ("云", "sz159363"),
    # 传媒
    ("广告", "sz159869"), ("影视", "sz159869"), ("游戏", "sz159869"), ("出版", "sz159869"),
    ("文化", "sz159869"),
    # 农业
    ("饲料", "sz159865"), ("种子", "sz159865"), ("农药", "sz159865"), ("化肥", "sz159865"),
    ("养殖", "sz159865"), ("生猪", "sz159865"), ("水产", "sz159865"),
    # 有色/贵金属（2026-09-29："锂"单字改细颗粒词——南华生物"碳酸锂业务"被单字命中误配）
    ("铜", "sh512400"), ("铝", "sh512400"), ("稀土", "sh512400"),
    ("锂矿", "sh512400"), ("锂盐", "sh512400"), ("碳酸锂", "sh512400"),
    ("氢氧化锂", "sh512400"),
    ("镍", "sh512400"), ("黄金", "sh518880"), ("白银", "sh518880"), ("锌", "sh512400"),
    # 煤炭/钢铁
    ("煤", "sh515220"), ("焦炭", "sh515220"), ("钢", "sh515210"), ("铁矿", "sh515210"),
    # 地产建筑建材
    ("地产", "sh512200"), ("物业", "sh512200"), ("水泥", "sh512200"), ("建材", "sh512200"),
    ("装修", "sh512200"), ("建筑", "sh512200"), ("玻璃", "sh512200"),
    # 2026-09-28 修正（宝哥：中成股份000151"成套设备出口和工程承包"被 ("工程") 误配地产）
    # "工程"单词过宽 → 收敛为建筑工程语义；国际工程/对外承包 → 基建
    ("国际工程", "sh516950"), ("对外承包", "sh516950"), ("工程承包", "sh516950"),
    ("土建", "sh512200"), ("建筑施工", "sh512200"), ("工程施工", "sh512200"),
    # 兜底的泛"工程"放到 LAST_RESORT 前的最后（词序特异优先）——由 _LAST_RESORT_ETF 处理
    # 消费
    ("服装", "sz159928"), ("纺织", "sz159928"), ("鞋", "sz159928"), ("珠宝", "sz159928"),
    ("化妆品", "sz159928"), ("食品", "sz159928"), ("饮料", "sz159928"), ("旅游", "sz159928"),
    ("酒店", "sz159928"), ("零售", "sz159928"), ("免税", "sz159928"), ("商品", "sz159928"), ("百货", "sz159928"), ("商场", "sz159928"),
    # 金融
    ("经纪", "sh512000"), ("证券", "sh512000"), ("期货", "sh512000"), ("寿险", "sh512070"),
    ("保险", "sh512070"), ("银行", "sh512800"), ("租赁", "sh512070"), ("担保", "sh512070"),
    # 军工
    ("雷达", "sh512710"), ("导弹", "sh512710"), ("卫星", "sh512710"), ("军工", "sh512710"),
    ("航空", "sh512710"), ("航天", "sh512710"),
    # 交运
    ("物流", "sz159928"), ("港口", "sz159928"), ("航运", "sz159928"), ("快递", "sz159928"),
    # 第三轮细颗粒词（2026-09-28 验证残留：环卫/中成药/供暖/引线框架/钼/BMS等）
    ("环卫", "sh512580"), ("环保", "sh512580"), ("固废", "sh512580"),
    ("中成药", "sh512170"), ("抗生素", "sh512170"),
    ("供暖", "sz159611"), ("供气", "sz159611"), ("热网", "sz159611"),
    ("引线框架", "sh588200"), ("LED", "sh588200"), ("液晶", "sh588200"), ("模组", "sh588200"),
    ("灯具", "sz159996"), ("照明", "sz159996"),
    ("BMS", "sz159755"), ("电动工具", "sh512710"), ("钻机", "sh512710"),
    ("钼", "sh512400"), ("钨", "sh512400"), ("锗", "sh512400"), ("镓", "sh512400"),
    ("面料", "sz159928"), ("混纺", "sz159928"), ("上衣", "sz159928"), ("外套", "sz159928"),
    ("管材", "sh512200"), ("教育培训", "sz159869"), ("教育", "sz159869"),
    ("交通", "sz159755"), ("烤箱", "sz159996"),
    ("连接", "sh588200"), ("电子纸", "sh588200"), ("显示器", "sh588200"),
    ("遮阳", "sz159996"), ("演艺", "sz159869"), ("演出", "sz159869"),
    ("网资", "sz159363"), ("互联网金融", "sh512000"),
    # 第四轮稀有词根（2026-09-28 词频分析：176只一次性稀有主营词，词根批补）
    ("杀菌", "sz159981"), ("杀虫", "sz159981"), ("硫酸", "sz159981"), ("乙醇", "sz159981"),
    ("酰胺", "sz159981"), ("钛白", "sz159981"), ("混炼胶", "sz159981"), ("聚", "sz159981"),
    ("电缆", "sh515880"), ("有线", "sh515880"), ("通讯", "sh515880"),
    ("风力发电", "sz159611"), ("发电", "sz159611"),
    ("粮油", "sz159928"), ("番茄", "sz159928"), ("餐饮", "sz159928"), ("口服液", "sh512170"),
    ("白介素", "sh512170"), ("肠胃", "sh512170"), ("胶囊", "sh512170"), ("试剂盒", "sh512170"),
    ("屈光", "sh512170"), ("检测", "sh512170"), ("体检", "sh512170"),
    ("苗木", "sz159865"), ("鸭绒", "sz159865"), ("羽绒", "sz159865"),
    ("地毯", "sz159996"), ("木地板", "sz159996"), ("装饰纸", "sz159996"), ("炊具", "sz159996"),
    ("印刷机", "sh512710"), ("量具", "sh512710"), ("精密件", "sh512710"), ("锻造", "sh512710"),
    ("反应堆", "sh512710"), ("核电", "sz159611"),
    ("供应链", "sz159928"), ("物流园", "sz159928"),
    ("林木", "sz159865"), ("木材", "sz159996"), ("图书", "sh512980"), ("报刊", "sh512980"),
    ("酒类", "sh512690"), ("葡萄酒", "sh512690"), ("啤酒", "sh512690"),
    ("算力", "sz159363"), ("平台运营", "sz159363"), ("运营服务", "sz159363"),
    ("双氧水", "sz159981"), ("铂", "sh512400"),
    # 2026-09-29：单字"酸"删除（"碳酸"="酸"字误配化工ETF；硫酸已有专门词条）
    ("学费", "sz159869"), ("住宿费", "sz159928"), ("短裤", "sz159928"), ("服装", "sz159928"),
    ("合金", "sh512400"), ("网", "sh515880"),
]

# 泛化兜底词（最后手段：specific 词全不命中才用，防漏网）
# 2026-09-28 宝哥怒斥后根治：过宽泛词（工程/设备/智能/材料/系统/机械/组件等）
# 全市场命中时大量误伤（烟气治理→基建/石化设备→军工/呼吸系统→AI/水电→地产）
# → 宽泛词一律不再直接定板块；_etfs_for_stock 词表未命中时回退原 specgpext 映射
_LAST_RESORT_ETF = []


# 个股 → ETF 手工覆盖（2026-09-28 宝哥令：specgpext 行业映射与炒作逻辑不符时纠正。
# 我爱我家000560=二手房中介，主业“经纪业务”被映射到券商515060，但二级市场按地产股炒）
_STOCK_ETF_OVERRIDE = {
    "002202": "sh516160",  # 金风科技2026-10-12宝哥抓错：风机整机被specgpext源数据(p6=516780)配到稀土ETF；主业风电设备对标新能源ETF
    "000560": "sz159707",  # 我爱我家：房产经纪对标地产ETF华宝（159707比512200流动性大+名称对口）
    "000504": "sh512170",  # 南华生物2026-09-29宝哥抓错：主营"细胞储存及检测收入；碳酸锂业务"，
    # 词表"锂"单字先命中→有色金属ETF，把主业"检测→医疗ETF"短路。二级市场按医药/生物概念炒，
    # 碳酸锂只是副业概念（智行生物借壳）。覆盖到医疗ETF。（概念层"锂电池概念"蹭梗不入）
    "000151": "sh516950",  # 中成股份：国际工程/一带一路按基建炒（9-28宝哥定"工程承包→基建"；
    # 申万"商贸零售"→消费是行业错位，手工覆盖统摄）
}

# 东财细分行业 → ETF 关键词兑底匹配（f100 如“专用设备”“电网设备”“白酒”等）
_KEYWORD_ETF = [
    ("电网", "sh516160"), ("电池", "sh516160"), ("储能", "sh516160"),
    ("风电", "sh516160"), ("核电", "sh516160"), ("电源", "sh516160"),
    ("白酒", "sh515170"), ("啤酒", "sh515170"), ("饮料", "sh515170"),
    ("中药", "sh512170"), ("医疗器械", "sh512170"), ("诊疗", "sh512170"),
    ("冶炼", "sh512400"), ("小金属", "sh512400"), ("工业金属", "sh512400"),
    ("贵金属", "sh512400"),
    ("软件", "sh515230"), ("IT服务", "sh512720"), ("计算机", "sh512720"),
    ("通信", "sh515880"),
    ("光学", "sh512480"), ("元器件", "sh512480"), ("面板", "sh512480"),
    ("消费电子", "sh512480"), ("印制", "sh512480"),
    ("券商", "sz399975"),
    ("游戏", "sh516010"), ("影视", "sh512980"), ("广告", "sh512980"),
    ("出版", "sh512980"),
    ("家居", "sz159996"),
    ("专用设备", "sh516320"), ("仪器", "sh516320"),
    ("航空", "sh512660"), ("航天", "sh512660"), ("兵器", "sh512660"),
    ("化学", "sh159870"), ("橡塑", "sh159870"), ("塑料", "sh159870"),
    ("农化", "sh159870"), ("纺织", "sh159870"), ("化纤", "sh159870"), ("涂料", "sh159870"),
    ("零售", "sz159928"), ("百货", "sz159928"), ("超市", "sz159928"),
    ("食品", "sh515170"), ("乳品", "sh515170"), ("休闲", "sh515170"),
    ("房地产", "sh512200"), ("物业", "sh512200"),
    ("房产经纪", "sh512200"), ("二手房", "sh512200"), ("地产中介", "sh512200"),
    ("银行", "sh512800"), ("保险", "sh512800"),
    ("冶铸", "sh515210"), ("钢构", "sh515210"),
    ("环保", "sh512580"),
    ("养殖", "sz159825"), ("种植", "sz159825"), ("饲料", "sz159825"),
    ("渔业", "sz159825"),
    ("汽车零部", "sh516110"), ("乘用车", "sh516110"), ("商用车", "sh516110"),
]

# ETF代码 → 展示名（关键词命中时用）
_ETF_NAME = {
    "sh516160": "新能源ETF", "sh515170": "食品饮料ETF", "sh512170": "医疗ETF",
    "sh512400": "有色金属ETF", "sh515230": "软件ETF", "sh512720": "计算机ETF",
    "sh515880": "通信ETF", "sh512480": "半导体ETF", "sz399975": "证券ETF",
    "sh516010": "游戏ETF", "sh512980": "传媒ETF", "sz159996": "家电ETF",
    "sh516320": "机械设备ETF", "sh512660": "军工ETF", "sh159870": "化工ETF",
    "sz159928": "消费ETF", "sh512200": "房地产ETF", "sh512800": "银行ETF",
    "sh515210": "钢铁ETF", "sh512580": "环保ETF", "sz159825": "农业ETF",
    "sh516110": "汽车ETF",
}

# 板块名称 → (ETF代码, ETF名)；东财行业板块，腾讯可查
_SECTOR_ETF_MAP = {
    "半导体": ("sh512480", "半导体ETF"),
    "煤炭": ("sh515220", "煤炭ETF"),
    "电力设备": ("sh516160", "新能源ETF"),
    "电力": ("sh159611", "电力ETF"),
    "化工": ("sh159870", "化工ETF"),
    "有色金属": ("sh512400", "有色金属ETF"),
    "有色": ("sh512400", "有色金属ETF"),
    "机械设备": ("sh516320", "机械设备ETF"),
    "机械": ("sh516320", "机械设备ETF"),
    "计算机": ("sh512720", "计算机ETF"),
    "软件": ("sh515230", "软件ETF"),
    "通信": ("sh515880", "通信ETF"),
    "国防军工": ("sh512660", "军工ETF"),
    "军工": ("sh512660", "军工ETF"),
    "医药": ("sh512170", "医疗ETF"),
    "医药生物": ("sh512170", "医疗ETF"),
    "食品饮料": ("sh515170", "食品饮料ETF"),
    "消费": ("sz159928", "消费ETF"),
    "家用电器": ("sz159996", "家电ETF"),
    "汽车": ("sh516110", "汽车ETF"),
    "光伏": ("sh515790", "光伏ETF"),
    "钢铁": ("sh515210", "钢铁ETF"),
    "银行": ("sh512800", "银行ETF"),
    "证券": ("sz399975", "证券ETF"),
    "房地产": ("sh512200", "房地产ETF"),
    "地产": ("sh512200", "房地产ETF"),
    "传媒": ("sh512980", "传媒ETF"),
    # ===== 2026-09-25 候选概念ETF监控（宝哥令：弯道超车叙事候选挂day池板块监控）=====
    # 代码经全量ETF名称扫描实测校准(2026-09-25); 无专门ETF的概念不硬挂, 用上位宽基
    "低空经济": ("sh561660", "通用航空ETF"),
    "通用航空": ("sh561660", "通用航空ETF"),
    "eVTOL": ("sh561660", "通用航空ETF"),
    "人形机器人": ("sh562500", "机器人ETF华夏"),
    "机器人": ("sh562500", "机器人ETF华夏"),
    "国产算力": ("sh512760", "芯片ETF国泰"),
    "算力": ("sh512760", "芯片ETF"),
    "芯片": ("sh512760", "芯片ETF"),
    "固态电池": ("sh512460", "电池ETF华夏"),
    "电池": ("sh512460", "电池ETF"),
    "卫星互联网": ("sh512630", "卫星ETF广发"),
    "卫星": ("sh512630", "卫星ETF"),
    "商业航天": ("sh563380", "航空航天ETF"),
    "创新药": ("sz159992", "创新药ETF银华"),
    "创新药出海": ("sh513120", "沪港深创新药ETF(出海口径)"),
    "游戏": ("sh516010", "游戏ETF"),
    "农业": ("sz159825", "农业ETF"),
    "农林牧渔": ("sz159825", "农业ETF"),
    "石油石化": ("sh561360", "石油天然气ETF"),
    "建筑": ("sh516970", "基建ETF"),
    "交通运输": ("sh561320", "交运ETF"),
    "航运": ("sh512660", "军工ETF"),  # 无航运ETF，兜底
    "电子": ("sh512480", "半导体ETF"),
    "化工·偏强": ("sh159870", "化工ETF"),
}

_CH_CACHE: Dict[str, Optional[str]] = {}


# ============ 通达信本地行业源（2026-09-24 宝哥令：specgpext.txt，零API） ============
_TDX_IND_SRC = r'C:\new_tdx64\T0002\hq_cache\specgpext.txt'
_TDX_IND_CACHE: Optional[Dict[str, tuple]] = None   # code -> (行业名, etf)

# ============ 板块ETF共振检测（2026-09-24 宝哥令：day池T1+高白可入必标注，零API） ============
_RES_ETFSIG_FILE = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "chan_backtest", "etf_signals_0924.json"))
_SPEC_NAMES_PATH = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "chan_backtest", "specgpext_etf_names.json"))
_RES_DATA: Optional[Dict[str, object]] = None       # {'etf_buys': {code: [dates]}, 'code_etfs': {code: [etf]}}
_RES_SIG_MTIME: Optional[float] = None


def tdx_industry(code: str) -> Optional[tuple]:
    """通达信本地行业归属：个股代码 -> (行业中文名/主营描述, 关联ETF代码)。零API。"""
    global _TDX_IND_CACHE
    code = str(code)[-6:]
    if _TDX_IND_CACHE is not None:
        return _TDX_IND_CACHE.get(code)
    m: Dict[str, tuple] = {}
    try:
        raw = open(_TDX_IND_SRC, encoding='gbk', errors='replace').read()
        for ln in raw.splitlines():
            p = ln.split('|')
            if len(p) < 7:
                continue
            c_, ind, etf = p[1], p[2], p[6].strip()
            if c_ and ind and ind != '-':
                m[c_[-6:]] = (ind, etf or '')
    except Exception:
        m = {}
    _TDX_IND_CACHE = m
    return m.get(code)



# 行业主流ETF对照（2026-09-28 15:24 宝哥令：specgpext 映射"主营业务最对口"的冷门ETF，
# 非市场上交易该行业的主流品种——茅台→冷门516130、万科→159768。行业文本命中下列词
# 时矫正为主流ETF，插在映射列表最前；影响 etf_resonance/sector_chan_summary 全链路）
_MAINSTREAM_ETF = [
    ("房地产", "sh512200"), ("房产", "sh512200"), ("开发经营", "sh512200"),
    ("证券", "sh512880"), ("券商", "sh512880"),
    ("银行", "sh512800"),
    ("保险", "sh512070"), ("非银", "sh512070"),
    ("白酒", "sh512690"), ("酿酒", "sh512690"), ("茅台", "sh512690"),
    ("寿险", "sh512800"), ("健康险", "sh512800"),
    ("冶炼", "sh512400"),
    ("半导体", "sh512480"), ("芯片", "sh512480"), ("集成电路", "sh512480"),
    ("光伏", "sh515790"),
    ("电池", "sh516160"), ("储能", "sh516160"), ("锂电", "sh516160"),
    ("军工", "sh512660"), ("国防", "sh512660"), ("航天", "sh512660"), ("航空", "sh512660"), ("兵器", "sh512660"),
    ("医疗", "sh512170"), ("医药", "sh512170"), ("中药", "sh512170"),
    ("软件", "sh515230"), ("计算机", "sh515230"), ("信息技术", "sh515230"),
    ("通信", "sh515880"), ("5G", "sh515880"),
    ("有色金属", "sh512400"), ("冶金", "sh512400"), ("矿业", "sh512400"),
    ("煤炭", "sh515220"), ("采煤", "sh515220"),
    ("钢铁", "sh515210"), ("钢构", "sh515210"),
    ("农业", "sz159825"), ("养殖", "sz159825"), ("种植", "sz159825"),
    ("化工", "sh159870"), ("化学", "sh159870"),
    ("汽车", "sh516110"), ("整车", "sh516110"),
    ("家电", "sz159996"), ("家用电器", "sz159996"),
    ("基建", "sh516950"), ("建筑施工", "sh516950"),
    ("传媒", "sh512980"), ("游戏", "sh512980"), ("影视", "sh512980"),
]

def _load_resonance_data() -> Optional[Dict[str, object]]:
    """懒加载 ETF买点表 + 个股→ETF映射；文件变化自动重载。"""
    global _RES_DATA, _RES_SIG_MTIME
    try:
        mt = os.path.getmtime(_RES_ETFSIG_FILE)
    except OSError:
        return _RES_DATA
    if _RES_DATA is not None and _RES_SIG_MTIME == mt:
        return _RES_DATA
    etf_buys: Dict[str, list] = {}
    try:
        with open(_RES_ETFSIG_FILE, encoding="utf-8") as f:
            etf_buys = json.load(f)
    except Exception:
        etf_buys = {}
    code_etfs: Dict[str, list] = {}
    try:
        raw = open(_TDX_IND_SRC, encoding='gbk', errors='replace').read()
        for ln in raw.splitlines():
            p = ln.split('|')
            if len(p) >= 7 and p[6].strip():
                c6 = p[1][-6:]
                ind_txt = p[2] or ''
                code_etfs.setdefault(c6, []).append(p[6].strip())
                # 2026-09-28 宝哥令：行业命中主流词 → 矫正为主流ETF（插最前，优先共振）
                for kw, metf in _MAINSTREAM_ETF:
                    if kw in ind_txt and metf not in code_etfs[c6]:
                        code_etfs[c6].insert(0, metf)
                        break
    except Exception:
        code_etfs = {}
    _RES_DATA = {'etf_buys': etf_buys, 'code_etfs': code_etfs}
    _RES_SIG_MTIME = mt
    return _RES_DATA




# ==================== ETF 30分买点（共振级别对齐 2026-09-28 宝哥令） ====================
_ETFM30_CACHE: Dict[str, Any] = {"ts": 0.0, "data": {}}   # {etf6: [(date, kind), ...]}
_ETFM30_TRADE_DAYS: Dict[str, list] = {}                 # {etf6: [最近交易日str...] 有序升序}
_ETFM30_TTL_SEC = 300   # 5分钟缓存：同一轮扫描内不重复拉


def etf_m30_buy_dates(etf_code: str, lookback_days: int = 10) -> Optional[list]:
    """ETF 30分买点日期列表（最近 lookback 天的三买/二买，级别与高白30分三买对应）。

    数据源：腾讯 30 分K（实时，比 tdx lc5 新鲜）；失败 → None（调用方回退日线口径）。
    缓存 TTL 5 分钟：同一轮扫描内同 ETF 不重复拉。
    附产：_ETFM30_TRADE_DAYS[etf6] = 最近全部交易日集合（9-28 宝哥：窗口按交易日算，
    自然日会把中秋/周末误算成过期）。
    """
    import datetime as _dt_r
    c6 = str(etf_code)[-6:]
    now = time.time()
    if now - _ETFM30_CACHE["ts"] < _ETFM30_TTL_SEC and c6 in _ETFM30_CACHE["data"]:
        return _ETFM30_CACHE["data"][c6]
    try:
        from data_provider.tencent_fetcher import TencentFetcher
        from src.services.chan_pine_engine import analyze
        f = TencentFetcher()
        # 2026-09-29 01:40 根治"反反复复"（宝哥怒斥）：腾讯30分K偶发拉取失败
        # 之前失败直接返回None → 服务链路 res 时有时无 → 加重试3次
        df30 = None
        for _try in range(5):
            try:
                df30 = f.get_minute_data(c6, period="m30", count=800)
            except Exception:
                df30 = None
            if df30 is not None and not df30.empty and len(df30) >= 100:
                break
            time.sleep(1.0 * (_try + 1))
        if df30 is None or df30.empty or len(df30) < 100:
            return None
        res30 = analyze(df30, period="m30")
        dates30 = res30.get("_dates") or [str(x)[:10] for x in df30["date"].astype(str)]
        # 9-28 交易日口径：最近全部交易日（唯一日期，按序）
        _trade = [d for d in dict.fromkeys(str(x)[:10] for x in df30["date"].astype(str))][-lookback_days:]
        _ETFM30_TRADE_DAYS[c6] = _trade   # 有序升序列表（9-28 修复：set乱序导致窗口取错）
        # 2026-09-29 00:40 宝哥抓漏：只收二买/三买漏了【一买】（基建ETF 9-28 13:30 一买被漏）
        # 宝哥 21:33 定论：板块 ETF 有买点或底背离=共振 → 一/二/三买+底背离+底盘背全收
        sigs = [s for s in res30.get("signals", []) if s.kind in
                ("一买", "二买", "三买", "底背离", "底盘背")]
        cutoff = (_dt_r.date.today() - _dt_r.timedelta(days=lookback_days)).isoformat()
        seen = []
        for sg in sigs:
            try:
                d = str(dates30[int(sg.x)])[:10]
            except (IndexError, TypeError, ValueError):
                continue
            if d >= cutoff and (d, sg.kind) not in seen:
                seen.append((d, sg.kind))
        _ETFM30_CACHE["ts"] = now
        _ETFM30_CACHE["data"][c6] = seen
        return seen
    except Exception:
        return None




# 非行业ETF黑名单（2026-09-28 19:28 宝哥令自查后落地）：宽基/风格因子/地域/主题类
# ——它们挂在行业映射上会误导共振判定（龙头股份→上海国企ETF式错配）。
# 判定基于 ETF 名称（specgpext_etf_names.json，605只，改配置后自动重拉）。
_NON_INDUSTRY_PAT = None  # lazy compiled


def _non_industry_match(etf6: str) -> bool:
    """ETF 是否属于宽基/风格/地域/主题类（不该当行业映射用）。"""
    global _NON_INDUSTRY_PAT
    import re as _re
    if _NON_INDUSTRY_PAT is None:
        _NON_INDUSTRY_PAT = _re.compile(
            r"增强|综指|指数|红利|低波|价值ETF|成长ETF|质量|现金流|央企|国企|A股ETF|A500|MSCI|中证2000|中证1000|中证500|国证2000|上证380|上证指数|沪深300|"
            r"基本面|责任|央视|中创|民企|双创|数字经济|信创|物联网|信息安全|区块链|碳中和|低碳|"
            r"养老|专精特新|VRETF|上海|杭州|浙江|湖北|成渝|长江|一带一路|G60|中国国企|"
            r"创业板50|创业板200|创业板综|创业板成长|科创综指|科创50|科创100|科创200|科创价值|科创成长|科技50|科技100|科技ETF")
    import json as _json
    try:
        nm = _NON_IND_NAMES.get(etf6)
        if nm is None:
            return False
        return bool(_NON_INDUSTRY_PAT.search(nm))
    except Exception:
        return False


_NON_IND_NAMES = {}


def _load_non_ind_names() -> None:
    """懒加载 specgpext ETF 名称表（605只）；无文件时空表（全部放行）。"""
    global _NON_IND_NAMES
    if _NON_IND_NAMES:
        return
    try:
        import json as _json
        _NON_IND_NAMES = _json.load(open(
            _SPEC_NAMES_PATH, encoding="utf-8"))
    except Exception:
        _NON_IND_NAMES = {}


_ETF_NAME_EXTRA = {
    "sh512690": "白酒/酒ETF", "sh512880": "券商ETF", "sh512800": "银行ETF",
    "sh512070": "证券保险ETF", "sh515790": "光伏ETF", "sh515220": "煤炭ETF",
    "sh515210": "钢铁ETF", "sh516110": "汽车ETF", "sh516950": "基建ETF",
    "sz159707": "地产ETF", "sz159755": "新能源车ETF", "sz159387": "创业板新能源ETF",
    "sz159983": "创新药ETF", "sh515980": "人工智能ETF", "sh515030": "新能源车ETF",
    "sz159992": "创新药ETF", "sh588200": "科创芯片ETF", "sz159869": "游戏ETF",
    "sh512710": "军工龙头ETF", "sz159825": "农业ETF", "sz159865": "养殖ETF",
    "sz159611": "电力ETF", "sz159363": "创业板AI ETF", "sh515880": "通信ETF",
    "sz159159": "基建ETF", "sh516980": "证券先锋ETF",
}
for _k, _v in _ETF_NAME_EXTRA.items():
    _ETF_NAME.setdefault(_k, _v)


def etf_display_name(etf_raw: str) -> str:
    """ETF 显示名：兼容有前缀(sh512690)/无前缀(512690) 两种 key；无名回退代码。"""
    e = str(etf_raw).strip()
    if not e:
        return ""
    n = _ETF_NAME.get(e)
    if n:
        return n
    mkt = 'sh' if e[0] in ('5', '6') else 'sz'
    n = _ETF_NAME.get(mkt + e) or _ETF_NAME.get(e[-6:])
    return n or e



def prefetch_etf_m30(codes: List[str]) -> int:
    """扫描前串行预热涉及的 ETF 30分缓存（2026-09-29 根治并发抖动）。

    12 worker 并发扫股时每只都拉 ETF m30 → 腾讯限流 → res 偶发空（时好时坏）。
    先串行预热（distinct ETF 数量有限 ~30），并发段只读缓存不打网络。
    返回预热成功的 ETF 数。
    """
    etfs = set()
    for c in codes:
        try:
            e = _etfs_for_stock(str(c)[-6:]) or []
            if e:
                etfs.add(str(e[0]))
        except Exception:
            continue
    ok = 0
    for etf in sorted(etfs):
        try:
            if etf_m30_buy_dates(etf) is not None:
                ok += 1
        except Exception:
            continue
    return ok


# ==================== 申万行业兑底（2026-09-29 宝哥定稿：板块制三层链路）====================
# specgpext p[6] 覆盖 86%；未覆盖 13.8%（南华生物式双主营）掉词表直配=误伤源。
# 改造：未命中 → 同花顺F10"所属申万行业"（一次抓取永久缓存，不设过期）→ SW一级行业 → ETF。
# 词表降为最后防线。SW一级行业 31 条全量映射（主流ETF，流动性优先）。
_SW_IND_PATH = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "chan_backtest", "sw_industry_cache.json"))
_SW_CACHE: Dict[str, dict] = {}
_SW_LOADED = False
_SW_FAIL_DATE_KEY = "_fail"

_SW_L1_ETF = {
    "农林牧渔": ("sz159825", "农业ETF"), "基础化工": ("sh159870", "化工ETF"),
    "钢铁": ("sh515210", "钢铁ETF"), "有色金属": ("sh512400", "有色金属ETF"),
    "电子": ("sh512480", "半导体ETF"), "汽车": ("sh516110", "汽车ETF"),
    "家用电器": ("sz159996", "家电ETF"), "食品饮料": ("sh515170", "食品饮料ETF"),
    "纺织服饰": ("sz159928", "消费ETF"), "轻工制造": ("sz159928", "消费ETF"),
    "医药生物": ("sh512170", "医疗ETF"), "公用事业": ("sz159611", "电力ETF"),
    "交通运输": ("sz159928", "消费ETF"), "房地产": ("sh512200", "房地产ETF"),
    "商贸零售": ("sz159928", "消费ETF"), "社会服务": ("sz159928", "消费ETF"),
    "银行": ("sh512800", "银行ETF"), "非银金融": ("sz399975", "证券ETF"),
    "综合": ("sz159928", "消费ETF"), "建筑材料": ("sh512200", "建材ETF"),
    "建筑装饰": ("sh516950", "基建ETF"), "电力设备": ("sh516160", "新能源ETF"),
    "国防军工": ("sh512660", "军工ETF"), "计算机": ("sh512720", "计算机ETF"),
    "传媒": ("sh512980", "传媒ETF"), "通信": ("sh515880", "通信ETF"),
    "煤炭": ("sh515220", "煤炭ETF"), "石油石化": ("sh159870", "化工ETF"),
    "环保": ("sh512580", "环保ETF"), "美容护理": ("sz159928", "消费ETF"),
    "机械设备": ("sh516320", "机械设备ETF"),
}

def _load_sw_cache() -> None:
    global _SW_CACHE, _SW_LOADED
    if _SW_LOADED:
        return
    try:
        _SW_CACHE = json.load(open(_SW_IND_PATH, encoding="utf-8"))
    except Exception:
        _SW_CACHE = {}
    _SW_LOADED = True

def _save_sw_cache() -> None:
    try:
        json.dump(_SW_CACHE, open(_SW_IND_PATH, "w", encoding="utf-8"),
                  ensure_ascii=False, sort_keys=True)
    except Exception:
        pass

def _fetch_ths_sw(code: str) -> Optional[dict]:
    """同花顺F10 个股页 → 所属申万行业 {l1,l2}。失败返回 None。走 Clash 代理 127.0.0.1:7897。"""
    import re as _re
    import urllib.request as _ur
    c = str(code)[-6:]
    try:
        op = _ur.build_opener(_ur.ProxyHandler(
            {'http': 'http://127.0.0.1:7897', 'https': 'http://127.0.0.1:7897'}))
        req = _ur.Request(
            f'http://basic.10jqka.com.cn/{c}/company.html',
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
                     'Referer': 'http://basic.10jqka.com.cn/'})
        html = op.open(req, timeout=15).read().decode('gbk', errors='replace')
        m = _re.search(r'所属申万行业[^<]*</strong>\s*<span[^>]*>([^<]+)</span>', html)
        if not m:
            return None
        parts = _re.split(r'[—\-–]', m.group(1))
        l1 = parts[0].strip()
        l2 = parts[1].strip() if len(parts) > 1 else ''
        if not l1:
            return None
        return {"l1": l1, "l2": l2}
    except Exception:
        return None

def sw_industry(code: str, max_fail_age_days: int = 30) -> Optional[dict]:
    """个股 → 申万行业缓存（一劳永逸：命中永久用；失败记日期 30 天后才重试防高频捾残；
    新面孔抓一次入库下次不再抓）。返回 {l1,l2} 或 None。"""
    import datetime as _dt
    c = str(code)[-6:]
    _load_sw_cache()
    got = _SW_CACHE.get(c)
    if got is not None:
        if _SW_FAIL_DATE_KEY in got:
            try:
                age = (_dt.date.today() - _dt.date.fromisoformat(got[_SW_FAIL_DATE_KEY])).days
                if age < max_fail_age_days:
                    return None
            except Exception:
                pass
        else:
            return got
    info = _fetch_ths_sw(c)
    _SW_CACHE[c] = info if info is not None else {_SW_FAIL_DATE_KEY: _dt.date.today().isoformat()}
    _save_sw_cache()
    return info

# ==================== 概念→ETF 映射（2026-09-29 宝哥令：高白追题材，概念>行业）====================
# 高白是炒作驱动策略：概念归属（东财 push2，一次抓取永久缓存）优先于申万行业。
# 概念表手工维护核心炒作叙事；未收录概念自动跳过（不误伤）。
_CONCEPT_ETF = [
    # 电子/算力链
    ("PCB", "sh512480"), ("覆铜板", "sh512480"), ("消费电子", "sh512480"),
    ("国产芯片", "sh512480"), ("半导体", "sh512480"), ("芯片", "sh512480"),
    ("存储芯片", "sh512480"), ("先进封装", "sh512480"), ("光刻机", "sh512480"),
    ("AI算力", "sh512760"), ("算力", "sh512760"), ("服务器", "sh512760"),
    ("CPO", "sh515880"), ("光模块", "sh515880"), ("液冷", "sh515880"),
    ("5G", "sh515880"), ("通信设备", "sh515880"),
    # 高端制造/机器人
    ("机器人", "sh562500"), ("人形机器人", "sh562500"), ("减速器", "sh562500"),
    ("工业母机", "sh516320"), ("智能制造", "sh516320"), ("工程机械", "sh516320"),
    # 军工
    ("军工电子", "sh512660"), ("国防军工", "sh512660"), ("商业航天", "sh512660"),
    ("卫星导航", "sh512660"),
    # 低空/新能源
    ("低空经济", "sh561660"), ("eVTOL", "sh561660"), ("通用航空", "sh561660"),
    ("固态电池", "sh516160"), ("钠离子电池", "sh516160"), ("锂电", "sh516160"),
    ("储能", "sh516160"), ("光伏", "sh515790"), ("风电", "sz159611"),
    # 医药/创新
    ("创新药", "sz159992"), ("CRO", "sh512170"), ("疫苗", "sh512170"),
    ("医疗器械", "sh512170"), ("中药", "sh512170"),
    # 其他题材
    ("白酒", "sh512690"), ("食品饮料", "sh515170"), ("免税", "sz159928"),
    ("跨境电商", "sz159928"), ("黄金", "sh518880"),
]
_CONCEPT_CACHE: Dict[str, list] = {}
_CONCEPT_LOADED = False
_CONCEPT_PATH = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "chan_backtest", "concept_industry_cache.json"))

# 东财概念缓存里的噪音（非题材驱动，不参与匹配）
_CONCEPT_NOISE = {
    "融资融券", "标普", "富时罗素", "MSCI", "深股通", "沪股通", "沪深港通",
    "破净股", "低市盈率", "低价股", "微盘股", "中字头", "国企改革", "央企改革",
    "2026中报预增", "2026中报扭亏", "2026中报首亏", "2026一季报", "昨日涨停",
    "昨日跌停", "昨日连板", "首板", "连板", "次新股", "江苏板块", "北京板块",
    "广东板块", "浙江板块", "上海板块", "安徽板块", "福建板块", "四川板块",
    "湖南板块", "湖北板块", "山东板块", "河南板块", "河北板块", "江西板块",
    "长江三角", "珠三角", "京津冀", "西部大开发", "机构重仓", "基金重仓",
    "社保重仓", "QFII重仓", "券商重仓", "百元股", "高送转", "股权转让", "举牌",
}

def _load_concept_cache() -> None:
    global _CONCEPT_CACHE, _CONCEPT_LOADED
    if _CONCEPT_LOADED:
        return
    try:
        _CONCEPT_CACHE = json.load(open(_CONCEPT_PATH, encoding="utf-8"))
    except Exception:
        _CONCEPT_CACHE = {}
    _CONCEPT_LOADED = True

def _concept_etf_for_stock(code: str) -> Optional[str]:
    """个股概念归属 -> 首个命中的概念ETF（无则 None）。概念层优先于行业层（高白炒作逻辑）。"""
    c = str(code)[-6:]
    _load_concept_cache()
    names = _CONCEPT_CACHE.get(c) or []
    if not names:
        return None
    for nm in names:
        if nm in _CONCEPT_NOISE:
            continue
        for kw, metf in _CONCEPT_ETF:
            if kw in nm:
                return metf
    return None

def _etfs_for_stock(code: str, prefer_concept: bool = False) -> Optional[list]:
    """个股 → 板块ETF列表。

    prefer_concept=True（高白）：概念层优先（炒作逻辑，如大亚圣象→PCB→半导体ETF），
    概念未命中回退行业链路；False（二买）：纯行业链路。
    行业链路优先级：
      1) _STOCK_ETF_OVERRIDE（手工纠正）
      2) specgpext code_etfs（通达信主营→ETF）
      3) 申万行业（同花顺一次抓取永久缓存）
      4) 主营关键词词表（最后防线）
    全部落空 → None。
    """
    c = str(code)[-6:]
    # 手工覆盖最高优先级（宝哥亲定口径，高于概念/行业一切自动判定）
    ov = _STOCK_ETF_OVERRIDE.get(c)
    if ov:
        return [ov]
    # 2026-09-29 宝哥令分流：高白=概念驱动（选股逻辑同频），二买=行业驱动
    if prefer_concept:
        _ce = _concept_etf_for_stock(c)
        if _ce:
            return [_ce]
    ov = _STOCK_ETF_OVERRIDE.get(c)
    if ov:
        return [ov]
    _load_non_ind_names()
    data = _load_resonance_data()
    if data:
        got = (data.get('code_etfs') or {}).get(c)
        if got:
            # 2026-09-28 黑名单过滤：宽基/风格/地域/主题ETF不作行业映射（龙头股份→上海国企式错配）
            _valid = [e for e in got if not _non_industry_match(str(e)[-6:])]
            if _valid:
                return _valid
            # 全部是黑名单 → 申万行业重判（见下）；仍未命中时回退原映射保覆盖
            _raw_fallback = list(got)
    # 2026-09-29 宝哥定稿：specgpext 未覆盖(13.8%) → 申万行业（同花顺一次抓取永久缓存）→ 板块ETF
    # （词表直配是南华生物"碳酸锂"误配有色的根源，降为最后防线）
    try:
        _sw = sw_industry(c)
        if _sw and _sw.get("l1"):
            _sw_etf = _SW_L1_ETF.get(_sw["l1"])
            if _sw_etf:
                return [_sw_etf[0]]
    except Exception:
        pass
    _txt = None
    ti = tdx_industry(c)
    if ti and ti[0]:
        _txt = ti[0]
    if not _txt:
        _txt = stock_business_desc(c) or ''
    for kw, metf in _MAINSTREAM_ETF:
        if kw in (_txt or ''):
            return [metf]
    for kw, metf in _KEYWORD_ETF:
        if kw in (_txt or ''):
            return [metf]
    for kw, metf in _BIZ_KEYWORD_ETF:
        if kw in (_txt or ''):
            return [metf]
    for kw, metf in _LAST_RESORT_ETF:
        if kw in (_txt or ''):
            return [metf]
    # 网络兜底层默认关闭（2026-09-28：东财行业接口不稳+逐只请求会把扫描拖死；
    # 需要时设环境变量 SECTOR_IND_FALLBACK=1 开启。本地词表已覆盖 91%+）
    if os.environ.get("SECTOR_IND_FALLBACK") == "1":
        ind = stock_industry(c)
    else:
        ind = None
    if ind:
        for kw, metf in _MAINSTREAM_ETF:
            if kw in ind:
                return [metf]
        for kw, metf in _KEYWORD_ETF:
            if kw in ind:
                return [metf]
        for kw, metf in _BIZ_KEYWORD_ETF:
            if kw in ind:
                return [metf]
        for kw, metf in _LAST_RESORT_ETF:
            if kw in ind:
                return [metf]
    # 词表未命中 → 回退原 specgpext 映射（保覆盖；宁可方向粗不空白）
    if "_raw_fallback" in locals():
        return _raw_fallback
    return None

def etf_resonance(code: str, obs_date: str, pre_days: int = 3, post_days: int = 2, level: str = "day", prefer_concept: bool = False) -> Optional[str]:
    """个股代码+观察日 → 板块共振标记。关联ETF在 obs前pre~后post自然日出过买点 → 返回ETF代码，否则 ''。数据缺失 → None。

    2026-09-28 级别对齐（宝哥令）：level='m30' 时对齐 30分买点（抓30分三买就跟板块ETF的
    30分三买共振，不跟日线买点共振）；默认 day 保持日线口径（day池二买用）。
    个股→ETF 映射优先 _STOCK_ETF_OVERRIDE（手工纠正，我爱我家000560→地产ETF512200），
    其次 specgpext（code_etfs）、再关键词兜底。
    """
    from datetime import date as _date, timedelta as _td
    try:
        d0 = _date.fromisoformat(str(obs_date)[:10])
    except (ValueError, TypeError):
        return None
    lo = (d0 - _td(days=pre_days)).isoformat()
    hi = (d0 + _td(days=post_days)).isoformat()

    c = str(code)[-6:]
    etfs = _etfs_for_stock(code, prefer_concept=prefer_concept)
    if not etfs:
        return ''

    # 2026-09-28 级别对齐：30分买点共振（ETF 30分K 实时算三买/二买）
    # 9-28 21:12 宝哥抓错：窗口按【交易日】算（自然日把中秋/周末算成过期），
    # pre_days 语义 = 最近 N 个交易日（buy 落在最近 N 个交易日内即命中）
    if level == "m30":
        for etf in etfs:
            m30s = etf_m30_buy_dates(etf) or []
            if not m30s:
                continue
            _td = _ETFM30_TRADE_DAYS.get(str(etf)[-6:]) or []
            # 最近 pre_days 个交易日（有序列表尾部）
            _win = set(_td[-pre_days:]) if len(_td) >= pre_days else set(_td)
            for d, _k in m30s:
                if str(d)[:10] in _win:
                    return str(etf)[-6:]
        return ''

    # day 级别：日线买点表（etf_signals_*.json，历史重建）
    data = _load_resonance_data()
    etf_buys = (data or {}).get('etf_buys', {})
    for etf in etfs:
        dates = etf_buys.get(str(etf)[-6:])
        if not dates:
            continue
        for d in dates:
            if lo <= str(d)[:10] <= hi:
                return str(etf)[-6:]
    return ''


def sector_chan_summary(sector_name: str, max_age_sec: int = 3600, etf_code: str = None) -> Optional[str]:
    """给定板块名，拉对应ETF的日线做缠论分析，返回结构摘要字符串。

    摘要格式："{ETF名}: {价格} 中枢{位置} 最新分型{x}@{日期} 近期信号{[(kind,date)...]}"
    无匹配ETF/数据失败 → 返回 None（调用方自行省略该字段）。
    结果缓存 max_age_sec 秒（同一板块重复调用不重复拉数）。
    """
    if not sector_name and not etf_code:
        return None
    sec_clean = str(sector_name or etf_code).split("·")[0].strip()
    cache_key = sec_clean + ("#" + str(etf_code) if etf_code else "")
    hit = _CH_CACHE.get(cache_key, "\0MISS\0")
    if hit != "\0MISS\0":
        # 缓存命中且未过期
        if isinstance(hit, tuple):
            ts, val = hit
            if time.time() - ts < max_age_sec:
                return val
        else:
            return hit
    map_hit = (etf_code, _ETF_NAME.get(etf_code)) if etf_code else _SECTOR_ETF_MAP.get(sec_clean)
    if not map_hit:
        # 1) 东财细分行业关键词 → ETF（如“消费电子”→半导体、“专用设备”→机械，比宽泛子串更准）
        for kw, etf_code in _KEYWORD_ETF:
            if kw in sec_clean:
                map_hit = (etf_code, _ETF_NAME.get(etf_code))
                break
    if not map_hit:
        # 2) 兑底：双向子串（宽泛名如“化工·偏强”→化工）
        for k, v in _SECTOR_ETF_MAP.items():
            if k and (k in sec_clean or sec_clean in k):
                map_hit = v
                break
    if not map_hit:
        _CH_CACHE[cache_key] = (time.time(), None)
        return None
    etf_code, etf_name = map_hit
    etf_name = etf_name or etf_code
    try:
        from data_provider.tencent_fetcher import TencentFetcher
        from src.services.chan_pine_engine import analyze as _chan
        fetcher = TencentFetcher()
        df = fetcher.get_daily_data(etf_code, days=250)
        if df is None or len(df) < 30:
            _CH_CACHE[cache_key] = (time.time(), None)
            return None
        res = _chan(df, period="day")
        dates = [str(d)[:10] for d in df["date"]]
        cur = float(df["close"].iloc[-1])
        # 中枢位置判定
        centers = res.get("centers", [])
        pos = "未知"
        if centers:
            c = centers[-1]
            zg, zd = float(c.zg), float(c.zd)
            if cur > zg:
                pos = "站上中枢上沿(强)"
            elif cur >= zd:
                pos = f"中枢内(上沿{zg:.2f}/下沿{zd:.2f})"
            else:
                pos = f"中枢下方({zg:.2f})"
        # 最近信号
        sig_tail = [s for s in res.get("signals", [])][-2:]
        sig_list = [(s.kind, dates[min(int(s.x), len(dates) - 1)]) for s in sig_tail] if sig_tail else []
        sig_str = "/".join(f"{k}@{d}" for k, d in sig_list) if sig_list else "近期无买卖点"
        last_fx = res.get("fractals", [])[-1] if res.get("fractals") else None
        fx = ("%s@%s" % ("顶" if last_fx.kind == 1 else "底", dates[last_fx.x])) if last_fx else "-"
        summary = f"{etf_name}: {'%.2f' % cur} 中枢{pos} 最新分型{fx} 近期信号{sig_list or '无'}"
        _CH_CACHE[cache_key] = (time.time(), summary)
        return summary
    except Exception:
        _CH_CACHE[cache_key] = (time.time(), None)
        return None


# ============ 个股行业归属（东财 clist f100 全市场一次拉 + 磁盘缓存，push2delay 备用域名优先） ============
_IND_CACHE_FILE = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "data", "cache", "stock_industry.json"))
_IND_MAP: Optional[Dict[str, str]] = None

# 通达信本地 specgpext.txt 主营描述（全市场 5578 行覆盖、零联网；东财行业名拉不动时的兑底）
_TDX_BIZ_MAP: Optional[Dict[str, str]] = None


def stock_business_desc(code: str) -> Optional[str]:
    """个股主营/业务描述（通达信 specgpext.txt p[2]，零联网全覆盖）；未知 → None。

    2026-09-26 夜修（宝哥：行业列空白）：东财行业缓存过期/拉不动时，
    行业展示层用主营描述兑底（如“风机及零部件销售”“石英玻璃材料”）。
    """
    global _TDX_BIZ_MAP
    if _TDX_BIZ_MAP is None:
        m: Dict[str, str] = {}
        try:
            import io
            p = r"C:\new_tdx64\T0002\hq_cache\specgpext.txt"
            for ln in io.open(p, encoding="gbk", errors="replace"):
                parts = ln.split("|")
                if len(parts) >= 3 and parts[1]:
                    m[parts[1][-6:]] = parts[2]
        except Exception:  # noqa: BLE001
            pass
        _TDX_BIZ_MAP = m
    return _TDX_BIZ_MAP.get(str(code)[-6:])


def stock_industry(code: str, max_age_hours: int = 24) -> Optional[str]:
    """个股东财行业归属（如“专用设备”）；失败/未知 → None。

    全市场一次拉 clist f12/f14/f100（备用域名 push2delay 优先、主域兑底、走代理），
    磁盘缓存 max_age_hours 小时；失败不写缓存，下次再试。
    """
    global _IND_MAP
    code = str(code)[-6:]
    if _IND_MAP is not None:
        return _IND_MAP.get(code)
    try:
        if os.path.exists(_IND_CACHE_FILE):
            doc = json.load(open(_IND_CACHE_FILE, encoding="utf-8"))
            if time.time() - doc.get("ts", 0) < max_age_hours * 3600:
                _IND_MAP = doc.get("map", {})
                return _IND_MAP.get(code)
    except Exception:
        pass
    px = {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}
    hosts = ["https://push2delay.eastmoney.com", "https://push2.eastmoney.com"]
    result: Dict[str, str] = {}
    # 2026-09-24：代理优先，代理不通自动回退直连（push2delay 直连实测可用）
    for host in hosts:
        for pxs in (px, None):
            try:
                import requests
                pn, total = 1, None
                while total is None or len(result) < total:
                    r = requests.get(host + "/api/qt/clist/get",
                                     params={"pn": pn, "pz": 600, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                                             "fs": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23",
                                             "fields": "f12,f14,f100"},
                                     proxies=pxs, timeout=15)
                    data = (r.json() or {}).get("data") or {}
                    total = data.get("total") or 0
                    for x in data.get("diff") or []:
                        c_, ind = x.get("f12"), x.get("f100")
                        if c_ and ind and ind != "-":
                            result[str(c_)[-6:]] = ind
                    if not data.get("diff"):
                        break
                    pn += 1
                    if pn > 20:
                        break
                if result:
                    break
            except Exception:
                continue
        if result:
            break
    if not result:
        return None
    _IND_MAP = result
    try:
        os.makedirs(os.path.dirname(_IND_CACHE_FILE), exist_ok=True)
        # 2026-09-24 修复：只有拉全（接近 total）才写缓存，避免截断缓存锁死 24h
        if total and len(result) >= total * 0.9:
            json.dump({"ts": time.time(), "map": result}, open(_IND_CACHE_FILE, "w", encoding="utf-8"), ensure_ascii=False)
    except Exception:
        pass
    return _IND_MAP.get(code)

_TDX_VIPDOC = r'C:\new_tdx64\vipdoc'
_MA60_CACHE = {"date": None}


def market_ma60_state() -> dict:
    """大盘多头状态（沪深300收盘>MA60）。通达信本地日线，零API，每日缓存。2026-09-25 宝哥定稿。"""
    import struct as _struct
    import time as _time
    today = _time.strftime('%Y-%m-%d')
    if _MA60_CACHE.get("date") == today:
        return _MA60_CACHE
    out = {"bull": None, "close": None, "ma60": None}
    try:
        p = os.path.join(_TDX_VIPDOC, 'sh', 'lday', 'sh000300.day')
        closes = []
        with open(p, 'rb') as f:
            while True:
                buf = f.read(32)
                if len(buf) < 32:
                    break
                d, o, h, l, c, vol, amt, _x = _struct.unpack('<IIIIIIii', buf)
                closes.append(c / 100.0)
        if len(closes) >= 60:
            cur = closes[-1]
            ma60 = sum(closes[-60:]) / 60.0
            out = {"bull": bool(cur > ma60), "close": round(cur, 2), "ma60": round(ma60, 2)}
    except Exception:
        pass
    _MA60_CACHE.clear()
    _MA60_CACHE.update({"date": today, **out})
    return _MA60_CACHE
