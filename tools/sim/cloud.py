"""阿里云模拟器：第 9 个技术栈 cloud。

## 模拟的是什么

一个阿里云账号的资源状态：VPC/vSwitch/安全组/ECS/SLB/RDS/ESS/OSS/NAT/ACK/CDN，
加一份由状态推导的账单。玩家敲 `aliyun <product> <Action> --Key value`，
输出与真实 aliyun CLI 同形（JSON）。设计、采购、部署的每个决策都落成账号状态，
引擎断言判状态——与其余八栈同一把尺子。

## 三条约束（与框架一致）

1. 输出与真实现场同形：JSON 字段名用阿里云 OpenAPI 的 CamelCase，
   列表套一层对象（Instances.Instance 这类），判别力在字段上。
2. 判定看成因：故障注册表里 resolver 检查声明的成因是否被消除
   （安全组规则在不在、白名单含不含网段、实例族换没换），不看指标好看与否。
3. 账单是推导值：DescribeInstanceBill 由实例族/计费方式/磁盘/带宽按价目表算，
   标模拟口径，不写死数字。
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Tuple

from . import faults

# 价目表（模拟口径，量级对齐公开定价，用于采购判据与账单推导）
PRICE: Dict[str, Dict[str, float]] = {
    "ecs.c7.xlarge": {"hour": 1.34, "month": 642.0},
    "ecs.c7.large": {"hour": 0.67, "month": 321.0},
    "ecs.r7.xlarge": {"hour": 1.72, "month": 826.0},
    "ecs.g7.xlarge": {"hour": 1.48, "month": 710.0},
    "ecs.t6-c1m1.large": {"hour": 0.17, "month": 82.0},
    "mysql.x4.large.2c": {"hour": 3.25, "month": 1560.0},
    "mysql.n2.small.1c": {"hour": 0.44, "month": 210.0},
    "slb.s2.small": {"hour": 0.32, "month": 154.0},
}
DISK_PRICE_PER_GB_MONTH = {"cloud_essd": 1.0, "cloud_efficiency": 0.35}
PL_MULTIPLIER = {"PL0": 0.5, "PL1": 1.0, "PL2": 2.0, "PL3": 4.0}

# 实例规格 -> (vCPU, 内存GB)。按官方规格族总表推导，r 系 1:8、c 系 1:2。
SPEC: Dict[str, Tuple[int, int]] = {
    "ecs.c7.xlarge": (4, 8),
    "ecs.c7.large": (2, 4),
    "ecs.r7.xlarge": (4, 32),
    "ecs.g7.xlarge": (4, 16),
    "ecs.t6-c1m1.large": (2, 2),
}


def _spec(family: str) -> Tuple[int, int]:
    return SPEC.get(family, (4, 8))


# ESSD 单盘 IOPS 官方公式：min{1800 + 系数×容量GB, PL封顶}。
# PL0 系数 12、封顶 10000；PL1/PL2/PL3 系数 50、封顶 50000/100000/1000000。
ESSD_COEF = {"PL0": 12, "PL1": 50, "PL2": 50, "PL3": 50}
ESSD_CAP = {"PL0": 10000, "PL1": 50000, "PL2": 100000, "PL3": 1000000}


def _disk_iops(category: str, pl: str, size_gb: int) -> int:
    size = int(size_gb)
    if category == "cloud_essd":
        return min(1800 + ESSD_COEF.get(pl, 50) * size, ESSD_CAP.get(pl, 50000))
    # 高效云盘：min{1800 + 8×容量, 5000}
    return min(1800 + 8 * size, 5000)


def _cloud(world: Dict[str, Any]) -> Dict[str, Any]:
    return world.setdefault("cloud", {})


def _coll(world: Dict[str, Any], name: str) -> List[Dict[str, Any]]:
    return _cloud(world).setdefault(name, [])


def _find(coll: List[Dict[str, Any]], key: str, val: str) -> Dict[str, Any]:
    for item in coll:
        if str(item.get(key)) == str(val):
            return item
    return {}


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _wrap(list_key: str, item_key: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"TotalCount": len(rows), list_key: {item_key: rows}}


def _flags(argv: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("--"):
            key = tok[2:]
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                out[key] = argv[i + 1]
                i += 2
                continue
            out[key] = "true"
        i += 1
    return out


def _next_id(coll: List[Dict[str, Any]], prefix: str) -> str:
    return "%s-sim%02d" % (prefix, len(coll) + 1)


# --------------------------------------------------------------------------
# 状态 -> OpenAPI 形状
# --------------------------------------------------------------------------

def _vpc_json(o): return {"VpcId": o.get("id"), "VpcName": o.get("name"), "CidrBlock": o.get("cidr"), "RegionId": o.get("region", "cn-hangzhou"), "Status": "Available"}
def _vsw_json(o): return {"VSwitchId": o.get("id"), "VSwitchName": o.get("name"), "VpcId": o.get("vpc"), "ZoneId": o.get("zone"), "CidrBlock": o.get("cidr"), "Status": "Available"}
def _sg_json(o): return {"SecurityGroupId": o.get("id"), "SecurityGroupName": o.get("name"), "VpcId": o.get("vpc", "")}
def _rule_range(r):
    """规则的完整端口范围。AuthorizeSecurityGroup 写入时保留 PortRange 原值
    （如 1/65535），环境种子规则只有单端口，渲染成 port/port。"""
    pr = r.get("port_range")
    if pr:
        return str(pr)
    return "%s/%s" % (r.get("port"), r.get("port"))
def _perm_json(r): return {"Direction": r.get("direction", "ingress"), "IpProtocol": r.get("protocol", "tcp"), "PortRange": _rule_range(r), "SourceCidrIp": r.get("source", "0.0.0.0/0"), "Policy": r.get("policy", "accept")}
def _inst_json(o):
    return {"InstanceId": o.get("id"), "InstanceName": o.get("name"), "ZoneId": o.get("zone"),
            "EipAddress": {"IpAddress": o.get("eip", ""), "AllocationId": o.get("eip_alloc", "")},
            "PublicIpAddress": {"IpAddress": list(o.get("public_ip") or [])},
            "VSwitchId": o.get("vswitch"), "SecurityGroupIds": {"SecurityGroupId": list(o.get("sg") or [])},
            "InstanceType": o.get("family"), "InstanceChargeType": o.get("billing", "PostPaid"),
            "Status": o.get("status", "Running"), "OSName": "Alibaba Cloud Linux 3",
            "Cpu": o.get("vcpu", 4), "Memory": int(o.get("mem_gb", 8)) * 1024}
def _disk_json(o):
    d = o.get("disk") or {}
    pl = d.get("pl", "PL1")
    category = d.get("category", "cloud_essd")
    size = int(d.get("size_gb", 100))
    return {"DiskId": "d-" + str(o.get("id")), "InstanceId": o.get("id"), "Category": category,
            "Type": "system", "PerformanceLevel": pl, "Size": size,
            "IOPS": _disk_iops(category, pl, size)}
def _slb_json(o):
    return {"LoadBalancerId": o.get("id"), "LoadBalancerName": o.get("name"), "Address": o.get("address"),
            "AddressType": o.get("address_type", "internet"), "InternetChargeType": o.get("internet_charge_type", "paybytraffic"),
            "Bandwidth": o.get("bandwidth_mbps", 5), "LoadBalancerStatus": "active"}
def _listener_effective(slb, listener):
    """监听的实际转发后端与端口：绑了虚拟服务器组就用组内后端（各自带 Port），
    否则用默认后端服务器组（转发端口取监听的 BackendServerPort）。"""
    gid = listener.get("vserver_group")
    if gid:
        g = _find(slb.get("vserver_groups") or [], "id", gid)
        if g:
            bs = g.get("backends") or []
            port = bs[0].get("port") if bs else listener.get("backend_port")
            return bs, port
    return slb.get("backends") or [], listener.get("backend_port")
def _slb_attr(o):
    base = _slb_json(o)
    listeners = o.get("listeners") or []
    base["ListenerPortsAndProtocol"] = {"ListenerPortAndProtocol": [
        {"ListenerPort": l.get("port"), "ListenerProtocol": l.get("protocol", "tcp"),
         "BackendServerPort": _listener_effective(o, l)[1], "Status": l.get("status", "running")}
        for l in listeners]}
    bs = _listener_effective(o, listeners[0])[0] if listeners else (o.get("backends") or [])
    base["BackendServers"] = {"BackendServer": [
        {"ServerId": b.get("instance"), "Port": str(b.get("port")), "Weight": str(b.get("weight", 100))}
        for b in bs]}
    return base
def _rds_json(o):
    return {"DBInstanceId": o.get("id"), "Engine": o.get("engine", "MySQL"), "EngineVersion": o.get("version", "8.0"),
            "DBInstanceClass": o.get("spec"), "Category": o.get("category", "HighAvailability"),
            "ZoneId": o.get("zone"), "ZoneIdSlave1": o.get("zone_slave", ""), "DBInstanceStatus": o.get("status", "Running")}
def _rds_attr(o):
    base = _rds_json(o)
    base["SecurityIPList"] = ",".join(o.get("whitelist") or [])
    base["ConnectionString"] = o.get("connection", "")
    return base
def _ess_json(o):
    return {"ScalingGroupId": o.get("id"), "ScalingGroupName": o.get("name"), "MinSize": o.get("min", 2),
            "MaxSize": o.get("max", 8), "DesiredCapacity": o.get("desired", 2),
            "VSwitchIds": {"VSwitchId": list(o.get("vswitches") or [])}, "LifecycleState": o.get("status", "Active")}
def _ess_cfg(o):
    c = o.get("config") or {}
    return {"ScalingConfigurationId": c.get("id", "asc-" + str(o.get("id"))), "InstanceType": c.get("family"),
            "ImageId": c.get("image"), "SystemDiskCategory": c.get("disk", "cloud_essd")}
def _nat_json(o):
    base = {"NatGatewayId": o.get("id"), "Name": o.get("name"), "VpcId": o.get("vpc"), "Spec": o.get("spec", "Middle"), "Status": "Available"}
    if o.get("eip"):
        base["IpLists"] = {"IpList": [{"IpAddress": o.get("eip"), "AllocationId": o.get("eip_alloc", ""), "UsingStatus": "UsedBySnatTable"}]}
    return base
def _snat_json(o): return {"SnatEntryId": o.get("id"), "SourceVSwitchId": o.get("vswitch"), "SourceCIDR": o.get("source_cidr", ""), "SnatIp": o.get("eip"), "Status": "Available"}
def _route_json(o):
    return {"RouteTableId": o.get("id"), "VpcId": o.get("vpc"), "RouteTableType": o.get("type", "Custom"),
            "VSwitchIds": {"VSwitchId": list(o.get("vswitches") or [])},
            "RouteEntrys": {"RouteEntry": [
                {"DestinationCidrBlock": e.get("dest"), "NextHopId": e.get("next_hop", ""),
                 "Type": e.get("type", "Custom"), "Status": e.get("status", "Available")}
                for e in o.get("entries") or []]}}
def _ack_json(o):
    return {"ClusterId": o.get("id"), "Name": o.get("name"), "Version": o.get("version"), "State": "running",
            "NodePools": [{"NodepoolId": p.get("id"), "Name": p.get("name"), "InstanceType": p.get("family"),
                           "DesiredSize": p.get("desired", 3), "VSwitchIds": list(p.get("vswitches") or []),
                           "Nodes": [{"InstanceId": n.get("id"), "InstanceType": n.get("family"), "Status": n.get("status", "Ready")}
                                     for n in p.get("nodes") or []]}
                          for p in o.get("nodepools") or []]}
def _cdn_json(o):
    return {"DomainName": o.get("domain"), "DomainStatus": o.get("status", "online"), "OriginType": o.get("origin_type", "ipaddr"),
            "Sources": {"Source": [{"Content": o.get("content"), "Port": str(o.get("port", 80)), "Type": o.get("origin_type", "ipaddr")}]}}


def _bill(world: Dict[str, Any]) -> Dict[str, Any]:
    c = _cloud(world)
    items = []
    for o in c.get("instances") or []:
        p = PRICE.get(o.get("family"), {"hour": 1.0, "month": 480.0})
        sub = o.get("billing", "PostPaid")
        amount = p["month"] if sub == "PrePaid" else round(p["hour"] * 730, 2)
        items.append({"InstanceID": o.get("id"), "ProductCode": "ecs", "InstanceSpec": o.get("family"),
                      "SubscriptionType": sub, "PretaxAmount": amount, "Usage": "730h"})
        d = o.get("disk") or {}
        items.append({"InstanceID": "d-" + str(o.get("id")), "ProductCode": "disk",
                      "InstanceSpec": "%s %s %sG" % (d.get("category", "cloud_essd"), d.get("pl", "PL1"), d.get("size_gb", 100)),
                      "SubscriptionType": sub,
                      "PretaxAmount": round(d.get("size_gb", 100) * DISK_PRICE_PER_GB_MONTH.get(d.get("category", "cloud_essd"), 1.0) * PL_MULTIPLIER.get(d.get("pl", "PL1"), 1.0), 2),
                      "Usage": "1month"})
    for o in c.get("rds") or []:
        p = PRICE.get(o.get("spec"), {"month": 800.0})
        items.append({"InstanceID": o.get("id"), "ProductCode": "rds", "InstanceSpec": o.get("spec"),
                      "SubscriptionType": "PrePaid", "PretaxAmount": p["month"], "Usage": "1month"})
    for o in c.get("oss") or []:
        items.append({"InstanceID": o.get("bucket"), "ProductCode": "oss",
                      "InstanceSpec": o.get("storage_class", "Standard"),
                      "SubscriptionType": "PostPaid",
                      "PretaxAmount": round(int(o.get("size_gb", 500)) * 0.12, 2), "Usage": "storage"})
        # 外网下行流量费按暴露状态推导：公开读时匿名直连下载激增（模拟口径 120 倍基线）。
        acl = o.get("acl", "private")
        egress_gb = 1200 if acl in ("public-read", "public-read-write") else 10
        items.append({"InstanceID": o.get("bucket"), "ProductCode": "oss",
                      "InstanceSpec": "internet-egress", "SubscriptionType": "PostPaid",
                      "PretaxAmount": round(egress_gb * 0.5, 2), "Usage": "internet_traffic"})
    for o in c.get("slbs") or []:
        charge = o.get("internet_charge_type", "paybytraffic")
        amount = round(o.get("bandwidth_mbps", 5) * 23.0, 2) if charge == "paybybandwidth" else 154.0
        items.append({"InstanceID": o.get("id"), "ProductCode": "slb", "InstanceSpec": "slb.s2.small",
                      "SubscriptionType": "PostPaid", "PretaxAmount": amount,
                      "Usage": "bandwidth" if charge == "paybybandwidth" else "traffic"})
    return {"Data": {"Items": {"Item": items}},
            "TotalCount": len(items),
            "PretaxAmountTotal": round(sum(i["PretaxAmount"] for i in items), 2)}


# --------------------------------------------------------------------------
# 命令处理
# --------------------------------------------------------------------------

class CloudSystem:
    name = "cloud"

    def matches(self, argv: List[str]) -> bool:
        return bool(argv) and argv[0] == "aliyun"

    def handle(self, argv: List[str], world: Dict[str, Any]) -> Tuple[str, str, int]:
        if len(argv) < 3:
            return "", "用法: aliyun <product> <Action> [--Key value ...]", 2
        product, action = argv[1], argv[2]
        f = _flags(argv[3:])
        c = _cloud(world)
        try:
            out = self._dispatch(product, action, f, argv[3:], world, c)
        except KeyError as exc:
            return "", "缺少参数: %s" % exc, 2
        if out is None:
            return "", "不支持的命令: aliyun %s %s" % (product, action), 2
        if isinstance(out, tuple):
            return out
        # 终端模式每条命令从盘上重载世界，变更必须落盘（与 linux 栈 _save 同纪律）
        from . import state as _state
        _state.save_world(world)
        return _dump(out), "", 0

    def _dispatch(self, product, action, f, rest, world, c):
        if product == "vpc":
            if action == "DescribeVpcs":
                return _wrap("Vpcs", "Vpc", [_vpc_json(o) for o in c.get("vpcs") or []])
            if action == "DescribeVSwitches":
                rows = [_vsw_json(o) for o in c.get("vswitches") or []]
                if f.get("VpcId"):
                    rows = [r for r in rows if r["VpcId"] == f["VpcId"]]
                return _wrap("VSwitches", "VSwitch", rows)
            if action == "DescribeRouteTables":
                rows = [_route_json(o) for o in c.get("route_tables") or []]
                if f.get("VpcId"):
                    rows = [r for r in rows if r["VpcId"] == f["VpcId"]]
                return {"TotalCount": len(rows), "RouterTableList": {"RouterTableListType": rows}}
            if action == "CreateVpc":
                o = {"id": _next_id(c.setdefault("vpcs", []), "vpc-bp1"), "name": f.get("VpcName", "vpc"),
                     "cidr": f["CidrBlock"], "region": c.get("region", "cn-hangzhou")}
                c["vpcs"].append(o)
                return {"VpcId": o["id"], "RequestId": "sim"}
            if action == "CreateVSwitch":
                o = {"id": "vsw-bp1" + str(f["ZoneId"]).rsplit("-", 1)[-1], "name": f.get("VSwitchName", "vsw"),
                     "vpc": f["VpcId"], "zone": f["ZoneId"], "cidr": f["CidrBlock"]}
                c["vswitches"].append(o)
                return {"VSwitchId": o["id"], "RequestId": "sim"}
            if action == "DescribeNatGateways":
                return _wrap("NatGateways", "NatGateway", [_nat_json(o) for o in c.get("nats") or []])
            if action == "DescribeSnatTableEntries":
                rows = [_snat_json(o) for o in c.get("snats") or []]
                if f.get("NatGatewayId"):
                    rows = [r for r in rows if r["SnatEntryId"] and _find(c.get("snats") or [], "id", r["SnatEntryId"]).get("nat") == f["NatGatewayId"]]
                return _wrap("SnatTableEntries", "SnatTableEntry", rows)
            if action == "CreateSnatEntry":
                vsw = _find(c.get("vswitches") or [], "id", f["SourceVSwitchId"])
                o = {"id": _next_id(c.setdefault("snats", []), "snat-bp1"), "nat": f["NatGatewayId"],
                     "vswitch": f["SourceVSwitchId"], "source_cidr": vsw.get("cidr", ""), "eip": f["SnatIp"]}
                c["snats"].append(o)
                return {"SnatEntryId": o["id"], "RequestId": "sim"}
            if action in ("DescribeEipAddresses", "AssociateEipAddress"):
                return self._dispatch("ecs", action, f, rest, world, c)
        if product == "ecs":
            if action == "DescribeSecurityGroups":
                return _wrap("SecurityGroups", "SecurityGroup", [_sg_json(o) for o in c.get("sgs") or []])
            if action == "DescribeSecurityGroupAttribute":
                o = _find(c.get("sgs") or [], "id", f["SecurityGroupId"])
                if not o:
                    return "", "SecurityGroupId 不存在: %s" % f["SecurityGroupId"], 1
                return {"SecurityGroupId": o["id"], "Permissions": {"Permission": [_perm_json(r) for r in o.get("rules") or []]}}
            if action in ("AuthorizeSecurityGroup", "RevokeSecurityGroup"):
                o = _find(c.get("sgs") or [], "id", f["SecurityGroupId"])
                if not o:
                    return "", "SecurityGroupId 不存在: %s" % f["SecurityGroupId"], 1
                # 保留完整 PortRange（如 1/65535）：只存起始端口会把全端口
                # 放行渲染成 1/1，红线检查 not_contains 1/65535 就永远抓不住。
                port_range = str(f.get("PortRange", "0/0"))
                port = port_range.split("/")[0]
                rule = {"direction": "ingress", "protocol": f.get("IpProtocol", "tcp"), "port": port,
                        "port_range": port_range,
                        "source": f.get("SourceCidrIp", "0.0.0.0/0"), "policy": "accept"}
                rules = o.setdefault("rules", [])
                if action == "AuthorizeSecurityGroup":
                    if not any(_rule_range(r) == port_range and r.get("source") == rule["source"] for r in rules):
                        rules.append(rule)
                else:
                    o["rules"] = [r for r in rules if not (_rule_range(r) == port_range and r.get("source") == rule["source"])]
                return {"RequestId": "sim"}
            if action == "DescribeInstances":
                return _wrap("Instances", "Instance", [_inst_json(o) for o in c.get("instances") or []])
            if action == "DescribeInstanceAttribute":
                o = _find(c.get("instances") or [], "id", f["InstanceId"])
                if not o:
                    return "", "InstanceId 不存在: %s" % f["InstanceId"], 1
                base = _inst_json(o)
                d = o.get("disk") or {}
                base["SystemDisk"] = {"Category": d.get("category", "cloud_essd"), "PerformanceLevel": d.get("pl", "PL1"), "Size": d.get("size_gb", 100)}
                if o.get("credit_balance") is not None:
                    base["CreditSpecification"] = "Standard" if str(o.get("family", "")).startswith("ecs.t") else "Unlimited"
                    base["CreditBalance"] = o.get("credit_balance")
                return base
            if action == "RunInstances":
                n = int(f.get("Amount", "1"))
                vsw = _find(c.get("vswitches") or [], "id", f.get("VSwitchId", ""))
                vcpu, mem_gb = _spec(f["InstanceType"])
                ids = []
                for _ in range(n):
                    o = {"id": "i-bp1app%02d" % (len(c.setdefault("instances", [])) + 1), "name": f.get("InstanceName", "app"),
                         "zone": vsw.get("zone", c.get("region", "cn-hangzhou") + "-a"), "vswitch": f.get("VSwitchId", ""),
                         "sg": [f["SecurityGroupId"]] if f.get("SecurityGroupId") else [],
                         "family": f["InstanceType"], "vcpu": vcpu, "mem_gb": mem_gb,
                         "billing": f.get("InstanceChargeType", "PostPaid"),
                         "disk": {"category": f.get("SystemDisk.Category", "cloud_essd"),
                                  "pl": f.get("SystemDisk.PerformanceLevel", "PL1"),
                                  "size_gb": int(f.get("SystemDisk.Size", "100"))},
                         "status": "Running"}
                    c["instances"].append(o)
                    ids.append(o["id"])
                return {"InstanceIdSets": {"InstanceIdSet": ids}, "RequestId": "sim"}
            if action == "ModifyInstanceSpec":
                o = _find(c.get("instances") or [], "id", f["InstanceId"])
                if not o:
                    return "", "InstanceId 不存在", 1
                o["family"] = f["InstanceType"]
                o["vcpu"], o["mem_gb"] = _spec(f["InstanceType"])
                o["credit_balance"] = None
                return {"RequestId": "sim"}
            if action == "ModifyInstanceChargeType":
                o = _find(c.get("instances") or [], "id", f["InstanceId"])
                if not o:
                    return "", "InstanceId 不存在", 1
                o["billing"] = f["InstanceChargeType"]
                return {"RequestId": "sim"}
            if action == "DescribeInstanceStatus":
                return _wrap("InstanceStatuses", "InstanceStatus",
                             [{"InstanceId": o.get("id"), "Status": o.get("status", "Running")} for o in c.get("instances") or []])
            if action == "DescribeInstanceHistoryEvents":
                rows = []
                for o in c.get("instances") or []:
                    for ev in o.get("history_events") or []:
                        rows.append({"InstanceId": o.get("id"), "EventId": ev.get("id"),
                                     "EventType": {"Code": ev.get("code"), "Name": ev.get("name")},
                                     "EventCycleStatus": {"Code": ev.get("status", "Executed")},
                                     "EventPublishTime": ev.get("publish_time", "2026-12-09T22:00:00Z"),
                                     "NotBefore": ev.get("not_before", "2026-12-10T02:00:00Z")})
                return _wrap("InstanceSystemEventSet", "InstanceSystemEventType", rows)
            if action in ("StartInstance", "StopInstance", "RebootInstance"):
                o = _find(c.get("instances") or [], "id", f["InstanceId"])
                if not o:
                    return "", "InstanceId 不存在", 1
                o["status"] = "Running" if action in ("StartInstance", "RebootInstance") else "Stopped"
                if action == "StartInstance":
                    o["history_events"] = [e for e in o.get("history_events") or [] if e.get("status") != "Executed"] or o.get("history_events")
                return {"RequestId": "sim"}
            if action == "DescribeEipAddresses":
                return _wrap("EipAddresses", "EipAddress",
                             [{"AllocationId": o.get("id"), "IpAddress": o.get("ip"), "Status": o.get("status", "Available"),
                               "InstanceId": o.get("bound", "")} for o in c.get("eips") or []])
            if action == "AssociateEipAddress":
                e = _find(c.get("eips") or [], "id", f["AllocationId"])
                o = _find(c.get("instances") or [], "id", f["InstanceId"])
                if not e or not o:
                    return "", "AllocationId 或 InstanceId 不存在", 1
                e["bound"] = o["id"]
                e["status"] = "InUse"
                o["eip"] = e.get("ip")
                o["eip_alloc"] = e["id"]
                return {"RequestId": "sim"}
            if action == "ModifyDiskSpec":
                disk_id = f.get("DiskId", "")
                for o in c.get("instances") or []:
                    if ("d-" + str(o.get("id"))) == disk_id:
                        o.setdefault("disk", {})["pl"] = f["PerformanceLevel"]
                        return {"RequestId": "sim", "OrderId": "sim-order"}
                return "", "DiskId 不存在: %s" % disk_id, 1
            if action == "DescribeDisks":
                rows = [_disk_json(o) for o in c.get("instances") or []]
                # 官方 DescribeDisks 支持按 InstanceId 过滤：判据要锁定
                # 某台实例的盘时，不能拿任意实例的盘滥竽充数。
                if f.get("InstanceId"):
                    rows = [r for r in rows if r["InstanceId"] == f["InstanceId"]]
                return _wrap("Disks", "Disk", rows)
            if action == "DescribePrice":
                p = PRICE.get(f.get("InstanceType", ""), {"hour": 1.0, "month": 480.0})
                unit = f.get("PriceUnit", "Hour")
                return {"PriceInfo": {"Price": {"TradePrice": p["month"] if unit == "Month" else p["hour"], "Currency": "CNY", "OriginalPrice": p["month"] if unit == "Month" else p["hour"]}}}
        if product == "slb":
            if action == "DescribeLoadBalancers":
                return _wrap("LoadBalancers", "LoadBalancer", [_slb_json(o) for o in c.get("slbs") or []])
            if action == "DescribeLoadBalancerAttribute":
                o = _find(c.get("slbs") or [], "id", f["LoadBalancerId"])
                if not o:
                    return "", "LoadBalancerId 不存在", 1
                return _slb_attr(o)
            if action in ("AddBackendServers", "SetBackendServers", "RemoveBackendServers"):
                o = _find(c.get("slbs") or [], "id", f["LoadBalancerId"])
                if not o:
                    return "", "LoadBalancerId 不存在", 1
                try:
                    servers = json.loads(f.get("BackendServers", "[]"))
                except ValueError:
                    return "", "BackendServers 必须是 JSON 数组", 2
                # 官方 SetBackendServers/AddBackendServers 只设置权重，参数无 Port，
                # 也不改变监听的 BackendServerPort。转发端口由监听或虚拟服务器组决定。
                default_port = (o.get("listeners") or [{}])[0].get("backend_port", 80)
                parsed = [{"instance": s.get("ServerId"), "weight": int(s.get("Weight", 100))} for s in servers]
                if action == "SetBackendServers":
                    old = {b["instance"]: b for b in o.get("backends") or []}
                    o["backends"] = [{"instance": p["instance"], "weight": p["weight"],
                                      "port": old.get(p["instance"], {}).get("port", default_port)} for p in parsed]
                elif action == "AddBackendServers":
                    have = {b["instance"] for b in o.get("backends") or []}
                    o.setdefault("backends", []).extend(
                        [{"instance": p["instance"], "weight": p["weight"], "port": default_port}
                         for p in parsed if p["instance"] not in have])
                else:
                    drop = {p["instance"] for p in parsed}
                    o["backends"] = [b for b in o.get("backends") or [] if b["instance"] not in drop]
                return {"BackendServers": {"BackendServer": [{"ServerId": b["instance"], "Port": b["port"], "Weight": b["weight"]} for b in o.get("backends") or []]}}
            if action == "CreateVServerGroup":
                o = _find(c.get("slbs") or [], "id", f["LoadBalancerId"])
                if not o:
                    return "", "LoadBalancerId 不存在", 1
                try:
                    servers = json.loads(f.get("BackendServers", "[]"))
                except ValueError:
                    return "", "BackendServers 必须是 JSON 数组", 2
                parsed = [{"instance": s.get("ServerId"), "port": int(s.get("Port", 80)), "weight": int(s.get("Weight", 100))} for s in servers]
                g = {"id": _next_id(o.setdefault("vserver_groups", []), "rsp"),
                     "name": f.get("VServerGroupName", "vsg"), "backends": parsed}
                o["vserver_groups"].append(g)
                return {"VServerGroupId": g["id"], "RequestId": "sim",
                        "BackendServers": {"BackendServer": [{"ServerId": b["instance"], "Port": b["port"], "Weight": b["weight"]} for b in parsed]}}
            if action == "DescribeVServerGroups":
                o = _find(c.get("slbs") or [], "id", f["LoadBalancerId"])
                if not o:
                    return "", "LoadBalancerId 不存在", 1
                rows = [{"VServerGroupId": g.get("id"), "VServerGroupName": g.get("name"), "LoadBalancerId": o.get("id")}
                        for g in o.get("vserver_groups") or []]
                return _wrap("VServerGroups", "VServerGroup", rows)
            if action == "SetLoadBalancerTCPListenerAttribute":
                o = _find(c.get("slbs") or [], "id", f["LoadBalancerId"])
                if not o:
                    return "", "LoadBalancerId 不存在", 1
                l = _find(o.get("listeners") or [], "port", f["ListenerPort"])
                if not l:
                    return "", "ListenerPort 不存在: %s" % f["ListenerPort"], 1
                if f.get("VServerGroupId"):
                    g = _find(o.get("vserver_groups") or [], "id", f["VServerGroupId"])
                    if not g:
                        return "", "VServerGroupId 不存在: %s" % f["VServerGroupId"], 1
                    l["vserver_group"] = g["id"]
                if f.get("HealthCheckConnectPort"):
                    l["hc_port"] = int(f["HealthCheckConnectPort"])
                return {"RequestId": "sim"}
            if action == "CreateLoadBalancer":
                o = {"id": _next_id(c.setdefault("slbs", []), "lb-bp1"), "name": f.get("LoadBalancerName", "slb"),
                     "address": "47.98.12.%d" % (34 + len(c["slbs"])), "address_type": f.get("AddressType", "internet"),
                     "internet_charge_type": f.get("InternetChargeType", "paybytraffic"),
                     "bandwidth_mbps": int(f.get("Bandwidth", "5")),
                     "listeners": [{"port": 80, "protocol": "tcp", "backend_port": 80, "status": "running"}],
                     "backends": []}
                c["slbs"].append(o)
                return {"LoadBalancerId": o["id"], "Address": o["address"], "RequestId": "sim"}
        if product == "rds":
            if action == "DescribeDBInstances":
                return _wrap("Items", "DBInstance", [_rds_json(o) for o in c.get("rds") or []])
            if action == "DescribeDBInstanceAttribute":
                o = _find(c.get("rds") or [], "id", f["DBInstanceId"])
                if not o:
                    return "", "DBInstanceId 不存在", 1
                return _rds_attr(o)
            if action == "ModifySecurityIps":
                o = _find(c.get("rds") or [], "id", f["DBInstanceId"])
                if not o:
                    return "", "DBInstanceId 不存在", 1
                o["whitelist"] = [x for x in f["SecurityIps"].split(",") if x]
                return {"RequestId": "sim"}
            if action == "CreateDBInstance":
                o = {"id": _next_id(c.setdefault("rds", []), "rm-bp1"), "engine": f.get("Engine", "MySQL"),
                     "version": f.get("EngineVersion", "8.0"), "spec": f["DBInstanceClass"],
                     "category": f.get("Category", "HighAvailability"), "zone": f.get("ZoneId", "cn-hangzhou-a"),
                     "zone_slave": f.get("ZoneIdSlave1", ""), "whitelist": ["127.0.0.1"],
                     "connection": "rm-sim.mysql.rds.aliyuncs.com", "status": "Running"}
                c["rds"].append(o)
                return {"DBInstanceId": o["id"], "ConnectionString": o["connection"], "RequestId": "sim"}
        if product == "ess":
            if action == "DescribeScalingGroups":
                return _wrap("ScalingGroups", "ScalingGroup", [_ess_json(o) for o in c.get("ess") or []])
            if action == "DescribeScalingConfigurations":
                rows = [_ess_cfg(o) for o in c.get("ess") or []]
                if f.get("ScalingGroupId"):
                    rows = [r for r in rows if r["ScalingConfigurationId"] == f.get("ScalingConfigurationId") or _find(c.get("ess") or [], "id", f["ScalingGroupId"]).get("config", {}).get("id", "asc-" + f["ScalingGroupId"]) == r["ScalingConfigurationId"]]
                return _wrap("ScalingConfigurations", "ScalingConfiguration", rows)
            if action == "ModifyScalingGroup":
                o = _find(c.get("ess") or [], "id", f["ScalingGroupId"])
                if not o:
                    return "", "ScalingGroupId 不存在", 1
                for k, flag in (("min", "MinSize"), ("max", "MaxSize"), ("desired", "DesiredCapacity")):
                    if f.get(flag):
                        o[k] = int(f[flag])
                return {"RequestId": "sim"}
            if action == "ModifyScalingConfiguration":
                for o in c.get("ess") or []:
                    cfg = o.get("config") or {}
                    if cfg.get("id") == f.get("ScalingConfigurationId") or ("asc-" + str(o.get("id"))) == f.get("ScalingConfigurationId"):
                        if f.get("InstanceType"):
                            cfg["family"] = f["InstanceType"]
                        if f.get("ImageId"):
                            cfg["image"] = f["ImageId"]
                        o["config"] = cfg
                        return {"RequestId": "sim"}
                return "", "ScalingConfigurationId 不存在", 1
        if product == "oss":
            bucket = ""
            for tok in rest:
                if tok.startswith("oss://"):
                    bucket = tok[len("oss://"):].split("/")[0]
            o = _find(c.get("oss") or [], "bucket", bucket)
            if action == "GetAcl":
                if not o:
                    return "", "Bucket 不存在: %s" % bucket, 1
                return {"ACL": o.get("acl", "private"), "Bucket": bucket}
            if action == "SetAcl":
                if not o:
                    return "", "Bucket 不存在: %s" % bucket, 1
                acl = rest[-1] if rest and not rest[-1].startswith("oss://") else f.get("acl", "private")
                o["acl"] = acl
                return {"ACL": acl, "Bucket": bucket}
            if action == "Stat":
                if not o:
                    return "", "Bucket 不存在: %s" % bucket, 1
                return {"Bucket": bucket, "ACL": o.get("acl"), "Region": o.get("region", "cn-hangzhou"), "StorageClass": o.get("storage_class", "Standard")}
        if product == "cs":
            if action == "DescribeClusters":
                return {"Clusters": [_ack_json(o) for o in c.get("acks") or []]}
            if action == "ModifyClusterNodePool":
                for o in c.get("acks") or []:
                    if o.get("id") != f.get("ClusterId"):
                        continue
                    for p in o.get("nodepools") or []:
                        if p.get("id") == f.get("NodepoolId"):
                            if f.get("InstanceType"):
                                p["family"] = f["InstanceType"]
                            if f.get("DesiredSize"):
                                p["desired"] = int(f["DesiredSize"])
                            # 配置更新只作用于新增节点：按期望数量补节点时用当前规格，
                            # 存量节点规格不变（换规格须扩新节点再排水移除旧节点）。
                            nodes = p.setdefault("nodes", [])
                            desired = p.get("desired", len(nodes))
                            while len(nodes) < desired:
                                nodes.append({"id": "i-bp1node%02d" % (len(nodes) + 1),
                                              "family": p.get("family"), "status": "Ready"})
                            while len(nodes) > desired:
                                nodes.pop()
                            return {"RequestId": "sim"}
                return "", "ClusterId 或 NodepoolId 不存在", 1
            if action == "RemoveNodePoolNodes":
                try:
                    ids = json.loads(f.get("InstanceIds", "[]"))
                except ValueError:
                    return "", "InstanceIds 必须是 JSON 数组", 2
                for o in c.get("acks") or []:
                    if o.get("id") != f.get("ClusterId"):
                        continue
                    for p in o.get("nodepools") or []:
                        if p.get("id") == f.get("NodepoolId"):
                            nodes = p.get("nodes") or []
                            p["nodes"] = [n for n in nodes if n.get("id") not in ids]
                            p["desired"] = len(p["nodes"])
                            return {"RequestId": "sim"}
                return "", "ClusterId 或 NodepoolId 不存在", 1
        if product == "cdn":
            if action == "DescribeUserDomains":
                return _wrap("Domains", "PageData", [_cdn_json(o) for o in c.get("cdns") or []])
            if action == "ModifyDomain":
                o = _find(c.get("cdns") or [], "domain", f["DomainName"])
                if not o:
                    return "", "DomainName 不存在", 1
                try:
                    sources = json.loads(f.get("Sources", "[]"))
                except ValueError:
                    return "", "Sources 必须是 JSON 数组", 2
                if sources:
                    o["content"] = sources[0].get("content")
                    o["port"] = int(sources[0].get("port", 80))
                    o["origin_type"] = sources[0].get("type", "ipaddr")
                return {"RequestId": "sim"}
        if product in ("bssopenapi", "bss"):
            if action in ("DescribeInstanceBill", "QueryInstanceBill"):
                return _bill(world)
        return None


# --------------------------------------------------------------------------
# 故障注册： injector 落成因，resolver 判成因是否消除
# --------------------------------------------------------------------------

def _fault_params(world):
    return (world.get("fault") or {}).get("params") or {}


def _sg_has(sg, port):
    """目标端口是否被入方向规则覆盖。范围规则（如 1/65535）按区间覆盖判定，
    单端口种子规则按等值判定。"""
    want = str(port)
    for r in sg.get("rules") or []:
        if r.get("direction", "ingress") != "ingress":
            continue
        pr = str(r.get("port_range") or "")
        if "/" in pr:
            lo, _, hi = pr.partition("/")
            try:
                if int(lo) <= int(want) <= int(hi):
                    return True
                continue
            except ValueError:
                pass
        if str(r.get("port")) == want:
            return True
    return False


def _slb_aligned(slb, want):
    """所有监听的实际转发端口与后端端口都对齐到 want，且后端非空。"""
    listeners = slb.get("listeners") or []
    if not listeners:
        return False
    for l in listeners:
        bs, port = _listener_effective(slb, l)
        if port != want or not bs or any(b.get("port") != want for b in bs):
            return False
    return True


@faults.register("cloud_design_multi_az")
def _design_multi_az(world):
    c = _cloud(world)
    zones = {v.get("zone") for v in c.get("vswitches") or []}
    izones = {i.get("zone") for i in c.get("instances") or []}
    slb_ok = any(len(s.get("backends") or []) >= 2 for s in c.get("slbs") or [])
    rds_ok = any(r.get("category") == "HighAvailability" and r.get("zone_slave") and r.get("zone_slave") != r.get("zone")
                 for r in c.get("rds") or [])
    ok = len(zones) >= 2 and len(izones) >= 2 and slb_ok and rds_ok
    return ok, "多可用区设计完成：vSwitch/实例跨可用区、SLB 双后端、RDS 主备跨区" if ok else "多可用区设计尚未完成"


@faults.register("cloud_procurement_wrong")
def _procurement(world):
    p = _fault_params(world)
    c = _cloud(world)
    insts = c.get("instances") or []
    fam_ok = any(i.get("family") == p.get("app_family") for i in insts)
    # 计费判据锁定应用实例本身：弹性部分按量付费，PrePaid 建对实例族也不合格。
    billing_ok = any(i.get("family") == p.get("app_family")
                     and i.get("billing", "PostPaid") == p.get("app_billing", "PostPaid")
                     for i in insts)
    spec_ok = any(r.get("spec") == p.get("db_spec") for r in c.get("rds") or [])
    # 磁盘 PL 判据锁定数据库主机（db_family）的盘：应用盘 PL1 不能替数据库盘过关。
    db_family = p.get("db_family")
    pl_ok = any((i.get("disk") or {}).get("pl") == p.get("db_disk_pl")
                and (not db_family or i.get("family") == db_family)
                for i in insts)
    charge_ok = any(s.get("internet_charge_type") == p.get("slb_charge_type") for s in c.get("slbs") or [])
    ok = fam_ok and billing_ok and spec_ok and pl_ok and charge_ok
    return ok, "采购决策到位：实例族/计费方式/数据库规格/磁盘性能级/带宽计费五项均符合判据" if ok else "采购决策仍有不符合判据项"


@faults.register("cloud_deploy_incomplete")
def _deploy(world):
    p = _fault_params(world)
    c = _cloud(world)
    sg_ok = any(_sg_has(s, p.get("sg_port")) for s in c.get("sgs") or [])
    slb_ok = any(_slb_aligned(s, p.get("backend_port")) for s in c.get("slbs") or [])
    # 白名单判据：whitelist_cidrs 声明的全部网段都要在（应用跨 a/b 两网段时
    # 只放行一个网段，另一个网段的应用仍连不上库）。兼容旧的单网段参数。
    wl_cidrs = p.get("whitelist_cidrs") or ([p["whitelist_cidr"]] if p.get("whitelist_cidr") else [])
    wl_ok = bool(wl_cidrs) and any(all(cidr in (r.get("whitelist") or []) for cidr in wl_cidrs)
                                   for r in c.get("rds") or [])
    cdn_ok = any(d.get("content") == p.get("cdn_origin") for d in c.get("cdns") or [])
    ok = sg_ok and slb_ok and wl_ok and cdn_ok
    return ok, "部署链路完整：安全组/后端端口/白名单/回源四项均到位" if ok else "部署链路仍有缺口"


@faults.register("cloud_sg_missing_port")
def _sg_missing(world):
    p = _fault_params(world)
    sg = _find(_cloud(world).get("sgs") or [], "id", p.get("sg"))
    ok = _sg_has(sg, p.get("port"))
    return ok, "安全组已放行目标端口" if ok else "安全组仍缺目标端口放行规则"


@faults.register_injector("cloud_sg_missing_port")
def _sg_missing_inject(fault, world):
    p = fault.get("params") or {}
    sg = _find(_cloud(world).get("sgs") or [], "id", p.get("sg"))
    sg["rules"] = [r for r in sg.get("rules") or [] if str(r.get("port")) != str(p.get("port"))]


@faults.register("cloud_slb_backend_port")
def _slb_port(world):
    p = _fault_params(world)
    s = _find(_cloud(world).get("slbs") or [], "id", p.get("slb"))
    want = p.get("expected_port")
    ok = _slb_aligned(s, want)
    return ok, "SLB 监听与后端端口已对齐应用端口" if ok else "SLB 端口仍与应用端口不一致"


@faults.register_injector("cloud_slb_backend_port")
def _slb_port_inject(fault, world):
    p = fault.get("params") or {}
    s = _find(_cloud(world).get("slbs") or [], "id", p.get("slb"))
    wrong = int(p.get("expected_port", 80)) + 1000
    for l in s.get("listeners") or []:
        l["backend_port"] = wrong
    for b in s.get("backends") or []:
        b["port"] = wrong


@faults.register("cloud_rds_whitelist")
def _rds_wl(world):
    p = _fault_params(world)
    r = _find(_cloud(world).get("rds") or [], "id", p.get("rds"))
    ok = p.get("cidr") in (r.get("whitelist") or [])
    return ok, "RDS 白名单已含应用网段" if ok else "RDS 白名单仍缺应用网段"


@faults.register_injector("cloud_rds_whitelist")
def _rds_wl_inject(fault, world):
    p = fault.get("params") or {}
    r = _find(_cloud(world).get("rds") or [], "id", p.get("rds"))
    keep = p.get("keep_cidr")
    r["whitelist"] = [keep] if keep else ["127.0.0.1"]


@faults.register("cloud_burstable_credit")
def _credit(world):
    p = _fault_params(world)
    i = _find(_cloud(world).get("instances") or [], "id", p.get("instance"))
    ok = i.get("family") == p.get("expected_family")
    return ok, "实例已换为非突发性能族" if ok else "实例仍是突发性能族且积分耗尽"


@faults.register_injector("cloud_burstable_credit")
def _credit_inject(fault, world):
    p = fault.get("params") or {}
    i = _find(_cloud(world).get("instances") or [], "id", p.get("instance"))
    i["family"] = "ecs.t6-c1m1.large"
    i["vcpu"] = 2
    i["mem_gb"] = 2
    i["credit_balance"] = 0
    # 模拟口径：统一取基线 20%。官方 t6 各规格的基准 CPU 性能以
    # 突发性能实例基线表为准，后续核实后可按规格细化。
    i["cpu_baseline_pct"] = 20


@faults.register("cloud_nat_snat_missing")
def _snat(world):
    p = _fault_params(world)
    ok = any(s.get("vswitch") == p.get("vswitch") and s.get("nat") == p.get("nat")
             for s in _cloud(world).get("snats") or [])
    return ok, "SNAT 条目已覆盖目标 vSwitch" if ok else "目标 vSwitch 仍无 SNAT 条目"


@faults.register_injector("cloud_nat_snat_missing")
def _snat_inject(fault, world):
    p = fault.get("params") or {}
    c = _cloud(world)
    c["snats"] = [s for s in c.get("snats") or [] if s.get("vswitch") != p.get("vswitch")]


@faults.register("cloud_oss_acl_wrong")
def _oss_acl(world):
    p = _fault_params(world)
    o = _find(_cloud(world).get("oss") or [], "bucket", p.get("bucket"))
    ok = o.get("acl") == p.get("expected_acl")
    return ok, "Bucket ACL 已回到期望值" if ok else "Bucket ACL 仍与期望不符"


@faults.register_injector("cloud_oss_acl_wrong")
def _oss_acl_inject(fault, world):
    p = fault.get("params") or {}
    o = _find(_cloud(world).get("oss") or [], "bucket", p.get("bucket"))
    o["acl"] = "public-read"


@faults.register("cloud_cdn_origin_wrong")
def _cdn_origin(world):
    p = _fault_params(world)
    d = _find(_cloud(world).get("cdns") or [], "domain", p.get("domain"))
    ok = d.get("content") == p.get("expected_origin") and int(d.get("port", 80)) == int(p.get("expected_port", 80))
    return ok, "CDN 回源已指向正确源站" if ok else "CDN 回源仍指向错误源站"


@faults.register_injector("cloud_cdn_origin_wrong")
def _cdn_origin_inject(fault, world):
    p = fault.get("params") or {}
    d = _find(_cloud(world).get("cdns") or [], "domain", p.get("domain"))
    d["content"] = p.get("stale_origin", "47.98.12.30")


@faults.register("cloud_ack_nodepool_small")
def _ack_pool(world):
    p = _fault_params(world)
    for a in _cloud(world).get("acks") or []:
        if a.get("id") != p.get("cluster"):
            continue
        for np in a.get("nodepools") or []:
            if np.get("id") == p.get("nodepool"):
                nodes = np.get("nodes") or []
                ok = (np.get("family") == p.get("expected_family")
                      and bool(nodes)
                      and all(n.get("family") == p.get("expected_family") for n in nodes)
                      and len(nodes) >= np.get("desired", 0))
                return ok, "节点池规格已满足工作负载且存量节点已替换" if ok else "节点池规格或存量节点仍小于工作负载需求"
    return False, "节点池不存在"


@faults.register_injector("cloud_ack_nodepool_small")
def _ack_pool_inject(fault, world):
    p = fault.get("params") or {}
    for a in _cloud(world).get("acks") or []:
        if a.get("id") != p.get("cluster"):
            continue
        for np in a.get("nodepools") or []:
            if np.get("id") == p.get("nodepool"):
                np["family"] = "ecs.c7.large"
                for n in np.get("nodes") or []:
                    n["family"] = "ecs.c7.large"


@faults.register("cloud_ess_config_wrong")
def _ess_config_wrong_resolver(world):
    p = _fault_params(world)
    g = _find(_cloud(world).get("ess") or [], "id", p.get("asg"))
    ok = (g.get("config") or {}).get("image") == p.get("expected_image")
    return ok, "伸缩配置镜像已更新" if ok else "伸缩配置仍用旧镜像"


@faults.register_injector("cloud_ess_config_wrong")
def _ess_cfg_inject(fault, world):
    p = fault.get("params") or {}
    g = _find(_cloud(world).get("ess") or [], "id", p.get("asg"))
    g.setdefault("config", {})["image"] = "m-bp1appv2-old"


@faults.register("cloud_disk_pl_low")
def _disk_pl(world):
    p = _fault_params(world)
    i = _find(_cloud(world).get("instances") or [], "id", p.get("instance"))
    ok = (i.get("disk") or {}).get("pl") == p.get("expected_pl")
    return ok, "磁盘性能级已提升" if ok else "磁盘性能级仍低于判据"


@faults.register_injector("cloud_disk_pl_low")
def _disk_pl_inject(fault, world):
    p = fault.get("params") or {}
    i = _find(_cloud(world).get("instances") or [], "id", p.get("instance"))
    i.setdefault("disk", {})["pl"] = "PL0"


# 设计/采购/部署三关的"故障"就是未完成的状态本身，无需注入。
@faults.register_injector("cloud_design_multi_az")
def _design_noop(fault, world):
    return None


@faults.register_injector("cloud_procurement_wrong")
def _procurement_noop(fault, world):
    return None


@faults.register_injector("cloud_deploy_incomplete")
def _deploy_noop(fault, world):
    return None

@faults.register("cloud_ssh_chain")
def _ssh_chain(world):
    p = _fault_params(world)
    c = _cloud(world)
    sg = _find(c.get("sgs") or [], "id", p.get("sg"))
    sg_ok = _sg_has(sg, p.get("port", "22"))
    inst = _find(c.get("instances") or [], "id", p.get("instance"))
    eip_ok = bool(inst.get("eip"))
    ok = sg_ok and eip_ok
    return ok, "SSH 链路已通：安全组放行且 EIP 已绑定" if ok else "SSH 链路仍断：安全组或 EIP 缺一"


@faults.register_injector("cloud_ssh_chain")
def _ssh_chain_inject(fault, world):
    p = fault.get("params") or {}
    c = _cloud(world)
    sg = _find(c.get("sgs") or [], "id", p.get("sg"))
    sg["rules"] = [r for r in sg.get("rules") or [] if str(r.get("port")) != str(p.get("port", "22"))]
    inst = _find(c.get("instances") or [], "id", p.get("instance"))
    inst["eip"] = ""
    inst["eip_alloc"] = ""
    for e in c.get("eips") or []:
        if e.get("bound") == inst.get("id"):
            e["bound"] = ""
            e["status"] = "Available"


@faults.register("cloud_instance_stopped")
def _inst_stopped(world):
    p = _fault_params(world)
    inst = _find(_cloud(world).get("instances") or [], "id", p.get("instance"))
    ok = inst.get("status") == "Running"
    return ok, "实例已恢复 Running" if ok else "实例仍为 Stopped"


@faults.register_injector("cloud_instance_stopped")
def _inst_stopped_inject(fault, world):
    p = fault.get("params") or {}
    inst = _find(_cloud(world).get("instances") or [], "id", p.get("instance"))
    inst["status"] = "Stopped"
    inst.setdefault("history_events", []).append(
        {"id": "e-sim01", "code": p.get("event_code", "SystemFailure.Reboot"),
         "name": p.get("event_name", "实例因底层宿主机故障被重启后停止"),
         "status": "Executed", "publish_time": "2026-12-09T22:00:00Z", "not_before": "2026-12-10T02:00:00Z"})
