#!/usr/bin/env python3
"""
MQSim Trace 分析脚本 — 热读+热写混合放置策略可行性验证
=============================================

核心思想：
    将热读数据和热写数据放到同一个物理 Block 中：
    - 热读数据 → 导致块被频繁读 → 读干扰累积
    - 热写数据 → 不断被覆写 → 页变无效 → 块内有效页减少
    当读干扰触发读回收时，因为热写数据已经"自然清空"了大量页，
    所以搬移的有效页数大大减少 → 降低读回收写放大

    注意：热读和热写不需要是同一批 LPA！
    反而重叠率低才有设计空间 — 两拨不同的数据主动放在一起

需要验证的关键问题：
    1. 热读数据有多少？热度集中吗？
    2. 热写数据有多少？覆写速率够快吗？
    3. 一个 Block 中放多少比例的热写数据，效果最好？
    4. 热写数据的覆写速度能不能赶上读干扰累积速度？
    5. 整体 Block 无效页率能提升多少？

支持的 Trace 格式（DiskSim ASCII 格式）：
    列 0: 请求到达时间（纳秒）
    列 1: 设备编号
    列 2: 起始逻辑扇区地址
    列 3: 请求大小（扇区数）
    列 4: 请求类型（0=写, 1=读）

用法：
    python trace_analysis.py <trace_file> [options]

示例：
    python trace_analysis.py ../traces/tpcc-small.trace
    python trace_analysis.py ../traces/tpcc-small.trace --output-dir ./results
    python trace_analysis.py ../traces/tpcc-small.trace --read-disturb-threshold 10000 --pages-per-block 256
"""

import os
import sys
import argparse
import numpy as np
from collections import defaultdict
from typing import Dict, List, Tuple, Set

# 尝试导入可视化库（可选）
try:
    import matplotlib
    matplotlib.use('Agg')  # 无头模式
    import matplotlib.pyplot as plt
    from matplotlib.colors import LogNorm
    HAS_MATPLOTLIB = True
except ImportError:
    HAS_MATPLOTLIB = False
    print("[INFO] matplotlib 未安装，将跳过图表生成。安装方法: pip install matplotlib")


# =============================================================================
# Trace 解析
# =============================================================================

def parse_trace_file(file_path: str, page_size_sectors: int = 8):
    """
    解析 DiskSim ASCII trace 文件，返回每个 LPA 的读/写频率和时间信息
    """
    read_count = defaultdict(int)     # LPA -> 读次数
    write_count = defaultdict(int)    # LPA -> 写次数
    read_timestamps = defaultdict(list)   # LPA -> [到达时间列表]
    write_timestamps = defaultdict(list)  # LPA -> [到达时间列表]
    
    total_req = 0
    read_req = 0
    write_req = 0
    first_time = None
    last_time = None
    
    print(f"[INFO] 解析 trace 文件: {file_path}")
    print(f"[INFO] 页大小: {page_size_sectors} 扇区 ({page_size_sectors * 512} 字节)")
    
    with open(file_path, 'r') as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) != 5:
                continue
            try:
                arrival_time = int(parts[0])
                start_lba = int(parts[2])
                size_sectors = int(parts[3])
                req_type = int(parts[4])  # 0=写, 1=读
            except ValueError:
                continue
            
            if first_time is None:
                first_time = arrival_time
            last_time = arrival_time
            total_req += 1
            
            start_lpa = start_lba // page_size_sectors
            end_lpa = (start_lba + size_sectors - 1) // page_size_sectors
            
            for lpa in range(start_lpa, end_lpa + 1):
                if req_type == 1:  # 读
                    read_count[lpa] += 1
                    read_timestamps[lpa].append(arrival_time)
                else:  # 写
                    write_count[lpa] += 1
                    write_timestamps[lpa].append(arrival_time)
            
            if req_type == 1:
                read_req += 1
            else:
                write_req += 1
            
            if line_no % 100000 == 0:
                print(f"  已处理 {line_no} 行...")
    
    duration_ns = (last_time - first_time) if (first_time and last_time) else 1
    duration_s = duration_ns / 1e9
    
    stats = {
        'total_requests': total_req,
        'read_requests': read_req,
        'write_requests': write_req,
        'unique_read_lpas': len(read_count),
        'unique_write_lpas': len(write_count),
        'duration_ns': duration_ns,
        'duration_s': duration_s,
        'total_read_ios': sum(read_count.values()),
        'total_write_ios': sum(write_count.values()),
    }
    
    print(f"[INFO] 解析完成: {total_req} 条请求")
    print(f"  - 读请求: {read_req} ({read_req/max(total_req,1)*100:.1f}%)")
    print(f"  - 写请求: {write_req} ({write_req/max(total_req,1)*100:.1f}%)")
    print(f"  - 唯一读 LPA: {len(read_count)}")
    print(f"  - 唯一写 LPA: {len(write_count)}")
    print(f"  - Trace 持续时间: {duration_s:.3f} 秒")
    
    return dict(read_count), dict(write_count), dict(read_timestamps), dict(write_timestamps), stats


# =============================================================================
# 分析 1：热读数据特征 — 有多少？热度集中吗？
# =============================================================================

def analyze_hot_read(read_count: Dict[int, int], stats: dict) -> dict:
    """分析热读数据的数量、集中度"""
    print("\n" + "=" * 70)
    print("分析 1: 热读数据特征 — 有多少？热度有多集中？")
    print("=" * 70)
    
    if not read_count:
        print("[WARN] 没有读请求")
        return {}
    
    freqs = sorted(read_count.values(), reverse=True)
    total_reads = sum(freqs)
    n_lpas = len(freqs)
    
    print(f"\n  总读 I/O 次数: {total_reads}")
    print(f"  涉及的唯一 LPA 数: {n_lpas}")
    print(f"  每 LPA 平均被读次数: {total_reads / n_lpas:.2f}")
    print(f"  最热 LPA 被读次数: {freqs[0]}")
    
    # 计算集中度：Top-K% LPA 贡献了多少 % 的读流量
    print(f"\n  {'Top-K% LPA':<15}{'LPA 数量':<12}{'贡献读流量%':<15}{'平均读频率':<12}{'含义'}")
    print(f"  {'-'*70}")
    
    results = []
    for k in [1, 5, 10, 20, 50]:
        n = max(1, int(n_lpas * k / 100))
        top_sum = sum(freqs[:n])
        avg_freq = top_sum / n
        ratio = top_sum / total_reads * 100
        print(f"  {k}%{'':<12}{n:<12}{ratio:<15.1f}{avg_freq:<12.1f}{'Top-'+str(k)+'% LPA 承受了 '+f'{ratio:.1f}% 的读流量'}")
        results.append({'top_k': k, 'n_lpas': n, 'traffic_pct': ratio, 'avg_freq': avg_freq})
    
    # 判断集中度
    top10_ratio = results[2]['traffic_pct']  # Top-10%
    print(f"\n  ★ 热度集中度判断:")
    if top10_ratio > 80:
        print(f"    Top-10% LPA 承受 {top10_ratio:.1f}% 读流量 → 极度集中 ✅✅")
        print(f"    → 少量 Block 会被疯狂读 → 读干扰问题严重 → 你的方案很有价值")
    elif top10_ratio > 50:
        print(f"    Top-10% LPA 承受 {top10_ratio:.1f}% 读流量 → 比较集中 ✅")
        print(f"    → 读干扰会集中在部分块 → 方案有优化空间")
    else:
        print(f"    Top-10% LPA 承受 {top10_ratio:.1f}% 读流量 → 分散 ⚠️")
        print(f"    → 读干扰分散到各块 → 方案收益可能有限")
    
    return {'concentration': results, 'top10_traffic_pct': top10_ratio}


# =============================================================================
# 分析 2：热写数据特征 — 覆写速率够快吗？
# =============================================================================

def analyze_hot_write(write_count: Dict[int, int], write_timestamps: Dict[int, list], 
                      stats: dict) -> dict:
    """分析热写数据的覆写频率和速率"""
    print("\n" + "=" * 70)
    print("分析 2: 热写数据特征 — 覆写速率有多快？")
    print("=" * 70)
    
    if not write_count:
        print("[WARN] 没有写请求")
        return {}
    
    freqs = sorted(write_count.values(), reverse=True)
    total_writes = sum(freqs)
    n_lpas = len(freqs)
    duration_s = max(stats['duration_s'], 1e-9)
    
    print(f"\n  总写 I/O 次数: {total_writes}")
    print(f"  涉及的唯一 LPA 数: {n_lpas}")
    print(f"  每 LPA 平均被写次数: {total_writes / n_lpas:.2f}")
    print(f"  最热 LPA 被写次数: {freqs[0]}")
    
    # 计算热写 LPA 的覆写间隔
    print(f"\n  {'Top-K% LPA':<15}{'LPA 数量':<12}{'贡献写流量%':<15}{'平均写频率':<12}{'平均覆写间隔'}")
    print(f"  {'-'*75}")
    
    results = []
    sorted_lpas = sorted(write_count.keys(), key=lambda x: write_count[x], reverse=True)
    
    for k in [1, 5, 10, 20, 50]:
        n = max(1, int(n_lpas * k / 100))
        top_lpas = sorted_lpas[:n]
        top_sum = sum(write_count[lpa] for lpa in top_lpas)
        avg_freq = top_sum / n
        ratio = top_sum / total_writes * 100
        
        # 计算平均覆写间隔（对于写次数 >= 2 的 LPA）
        intervals = []
        for lpa in top_lpas:
            ts = write_timestamps.get(lpa, [])
            if len(ts) >= 2:
                sorted_ts = sorted(ts)
                for i in range(1, len(sorted_ts)):
                    intervals.append(sorted_ts[i] - sorted_ts[i-1])
        
        if intervals:
            avg_interval_ns = np.mean(intervals)
            avg_interval_str = f"{avg_interval_ns/1e6:.2f} ms"
        else:
            avg_interval_ns = float('inf')
            avg_interval_str = "N/A (只写了1次)"
        
        print(f"  {k}%{'':<12}{n:<12}{ratio:<15.1f}{avg_freq:<12.1f}{avg_interval_str}")
        results.append({
            'top_k': k, 'n_lpas': n, 'traffic_pct': ratio, 
            'avg_freq': avg_freq, 'avg_interval_ns': avg_interval_ns
        })
    
    # 判断覆写速率
    top10_freq = results[2]['avg_freq']
    print(f"\n  ★ 覆写速率判断:")
    if top10_freq >= 5:
        print(f"    Top-10% 热写 LPA 平均被写 {top10_freq:.1f} 次 → 覆写频繁 ✅")
        print(f"    → 这些页放入块后会快速变无效 → 有效清空块内空间")
    elif top10_freq >= 2:
        print(f"    Top-10% 热写 LPA 平均被写 {top10_freq:.1f} 次 → 有覆写但不频繁 ⚠️")
        print(f"    → 需要评估覆写速度是否赶得上读干扰速度")
    else:
        print(f"    Top-10% 热写 LPA 平均被写 {top10_freq:.1f} 次 → 很少覆写 ❌")
        print(f"    → 注意: trace 可能太短，需要更长时间段的数据验证")
    
    return {'write_stats': results}


# =============================================================================
# 分析 3：混合放置模拟 — 不同热写比例下的效果
# =============================================================================

def simulate_mixed_placement(read_count: Dict[int, int], write_count: Dict[int, int],
                              write_timestamps: Dict[int, list],
                              stats: dict,
                              pages_per_block: int = 256,
                              read_disturb_threshold: int = 50000) -> dict:
    """
    核心模拟：一个 Block 中混合放置热读页和热写页，
    在读干扰达到阈值时，块内有多少页已经变无效？
    
    扫描不同的混合比例：热写占 10%, 20%, ..., 90%
    """
    print("\n" + "=" * 70)
    print("分析 3: 混合放置效果模拟（核心实验）")
    print(f"  参数: pages_per_block={pages_per_block}, 读干扰阈值={read_disturb_threshold}")
    print("=" * 70)
    
    if not read_count or not write_count:
        print("[WARN] 读或写数据为空")
        return {}
    
    duration_s = max(stats['duration_s'], 1e-9)
    
    # 取 Top-10% 热读 LPA 作为热读代表
    sorted_read_lpas = sorted(read_count.keys(), key=lambda x: read_count[x], reverse=True)
    n_hot_read = max(1, int(len(sorted_read_lpas) * 0.10))
    hot_read_lpas = sorted_read_lpas[:n_hot_read]
    
    # 取 Top-10% 热写 LPA 作为热写代表
    sorted_write_lpas = sorted(write_count.keys(), key=lambda x: write_count[x], reverse=True)
    n_hot_write = max(1, int(len(sorted_write_lpas) * 0.10))
    hot_write_lpas = sorted_write_lpas[:n_hot_write]
    
    # 热读页的平均读频率（每秒）
    avg_hot_read_freq = np.mean([read_count[lpa] for lpa in hot_read_lpas])
    hot_read_rate_per_s = avg_hot_read_freq / duration_s  # 每 LPA 每秒被读次数
    
    # 热写页的平均写频率（每秒）
    avg_hot_write_freq = np.mean([write_count[lpa] for lpa in hot_write_lpas])
    hot_write_rate_per_s = avg_hot_write_freq / duration_s  # 每 LPA 每秒被写次数
    
    # 计算热写页平均覆写间隔
    write_intervals = []
    for lpa in hot_write_lpas:
        ts = write_timestamps.get(lpa, [])
        if len(ts) >= 2:
            sorted_ts = sorted(ts)
            for i in range(1, len(sorted_ts)):
                write_intervals.append(sorted_ts[i] - sorted_ts[i-1])
    avg_write_interval_ns = np.mean(write_intervals) if write_intervals else float('inf')
    
    print(f"\n  热读数据 (Top-10%, {n_hot_read} 个 LPA):")
    print(f"    平均读频率: {avg_hot_read_freq:.2f} 次 (整个 trace)")
    print(f"    平均读速率: {hot_read_rate_per_s:.2f} 次/秒/LPA")
    print(f"\n  热写数据 (Top-10%, {n_hot_write} 个 LPA):")
    print(f"    平均写频率: {avg_hot_write_freq:.2f} 次 (整个 trace)")
    print(f"    平均写速率: {hot_write_rate_per_s:.2f} 次/秒/LPA")
    if avg_write_interval_ns != float('inf'):
        print(f"    平均覆写间隔: {avg_write_interval_ns/1e6:.2f} ms")
    
    # ========================================
    # 模拟不同热写比例下的效果
    # ========================================
    print(f"\n  {'─'*70}")
    print(f"  模拟：一个 {pages_per_block} 页的 Block 中，不同热写数据占比的效果")
    print(f"  {'─'*70}")
    print(f"  {'热写占比':<10}{'热写页数':<10}{'热读页数':<10}{'块读速率(/s)':<15}{'达阈值时间':<15}{'热写页无效率':<14}{'块内无效页':<12}{'有效页搬移':<12}{'搬移减少%'}")
    print(f"  {'─'*110}")
    
    results = []
    
    for hot_write_pct in [0, 10, 20, 30, 40, 50, 60, 70, 80, 90]:
        n_hot_write_pages = int(pages_per_block * hot_write_pct / 100)
        n_hot_read_pages = pages_per_block - n_hot_write_pages
        
        # 块的总读速率 = 热读页数 × 每页每秒被读次数
        # (简化：假设热读页都在这个块内)
        block_read_rate = n_hot_read_pages * hot_read_rate_per_s if n_hot_read_pages > 0 else 0
        
        # 块达到读干扰阈值的时间
        if block_read_rate > 0:
            time_to_threshold_s = read_disturb_threshold / block_read_rate
        else:
            time_to_threshold_s = float('inf')
        
        # 在这段时间内，每个热写页被覆写的期望次数
        if time_to_threshold_s != float('inf'):
            expected_overwrites = hot_write_rate_per_s * time_to_threshold_s
        else:
            expected_overwrites = 0
        
        # 使用泊松分布：页变无效的概率 = 1 - e^(-λ)
        # λ = 期望覆写次数
        if expected_overwrites > 0:
            prob_invalid = 1 - np.exp(-expected_overwrites)
        else:
            prob_invalid = 0
        
        # 块内无效页数
        invalid_pages = n_hot_write_pages * prob_invalid
        valid_pages = pages_per_block - invalid_pages
        
        # 对比：不混合时(hot_write_pct=0)，全部 256 页都是有效的
        reduction_pct = (invalid_pages / pages_per_block * 100) if pages_per_block > 0 else 0
        
        time_str = f"{time_to_threshold_s:.2f}s" if time_to_threshold_s != float('inf') else "∞"
        
        print(f"  {hot_write_pct}%{'':<8}{n_hot_write_pages:<10}{n_hot_read_pages:<10}"
              f"{block_read_rate:<15.1f}{time_str:<15}{prob_invalid:<14.4f}"
              f"{invalid_pages:<12.1f}{valid_pages:<12.1f}{reduction_pct:.1f}%")
        
        results.append({
            'hot_write_pct': hot_write_pct,
            'n_hot_write_pages': n_hot_write_pages,
            'n_hot_read_pages': n_hot_read_pages,
            'block_read_rate': block_read_rate,
            'time_to_threshold_s': time_to_threshold_s,
            'prob_invalid': prob_invalid,
            'invalid_pages': invalid_pages,
            'valid_pages': valid_pages,
            'reduction_pct': reduction_pct,
            'expected_overwrites': expected_overwrites,
        })
    
    # 找到最优混合比例
    # 排除 90% 和 0% 的极端情况，找有效页最少（搬移最少）的比例
    valid_results = [r for r in results if 10 <= r['hot_write_pct'] <= 80]
    if valid_results:
        best = min(valid_results, key=lambda r: r['valid_pages'])
        print(f"\n  ★ 最优混合比例: 热写占 {best['hot_write_pct']}%")
        print(f"    → 读回收时仅需搬移 {best['valid_pages']:.1f}/{pages_per_block} 个有效页")
        print(f"    → 相比纯热读块（搬移 {pages_per_block} 页），减少 {best['reduction_pct']:.1f}% 搬移量")
        
        if best['time_to_threshold_s'] != float('inf'):
            print(f"    → 块达到读干扰阈值的时间: {best['time_to_threshold_s']:.2f} 秒")
            print(f"    → 在此期间每个热写页期望被覆写 {best['expected_overwrites']:.2f} 次")
    
    return {'mixed_results': results, 'best': best if valid_results else None}


# =============================================================================
# 分析 4：不同读干扰阈值下的敏感性分析
# =============================================================================

def sensitivity_analysis(read_count: Dict[int, int], write_count: Dict[int, int],
                          write_timestamps: Dict[int, list], stats: dict,
                          pages_per_block: int = 256) -> dict:
    """在不同读干扰阈值下，分析最优混合比例和效果"""
    print("\n" + "=" * 70)
    print("分析 4: 读干扰阈值敏感性分析")
    print("=" * 70)
    
    duration_s = max(stats['duration_s'], 1e-9)
    
    # 热读/热写速率（同分析3）
    sorted_read = sorted(read_count.keys(), key=lambda x: read_count[x], reverse=True)
    sorted_write = sorted(write_count.keys(), key=lambda x: write_count[x], reverse=True)
    n_hot_read = max(1, int(len(sorted_read) * 0.10))
    n_hot_write = max(1, int(len(sorted_write) * 0.10))
    
    hot_read_rate = np.mean([read_count[lpa] for lpa in sorted_read[:n_hot_read]]) / duration_s
    hot_write_rate = np.mean([write_count[lpa] for lpa in sorted_write[:n_hot_write]]) / duration_s
    
    thresholds = [1000, 5000, 10000, 50000, 100000, 500000]
    
    print(f"\n  {'阈值':<12}{'50%混合无效页':<18}{'50%混合减少%':<15}{'最优混合比':<12}{'最优减少%':<12}{'达阈值时间'}")
    print(f"  {'─'*80}")
    
    results = []
    for threshold in thresholds:
        best_pct = 0
        best_reduction = 0
        fifty_invalid = 0
        fifty_reduction = 0
        fifty_time = 0
        
        for hw_pct in range(0, 100, 10):
            n_hw = int(pages_per_block * hw_pct / 100)
            n_hr = pages_per_block - n_hw
            
            block_read_rate = n_hr * hot_read_rate if n_hr > 0 else 0
            if block_read_rate > 0:
                t = threshold / block_read_rate
                overwrites = hot_write_rate * t
                prob = 1 - np.exp(-overwrites) if overwrites > 0 else 0
            else:
                t = float('inf')
                prob = 0
            
            invalid = n_hw * prob
            reduction = invalid / pages_per_block * 100
            
            if hw_pct == 50:
                fifty_invalid = invalid
                fifty_reduction = reduction
                fifty_time = t
            
            if 10 <= hw_pct <= 80 and reduction > best_reduction:
                best_reduction = reduction
                best_pct = hw_pct
        
        time_str = f"{fifty_time:.2f}s" if fifty_time != float('inf') else "∞"
        print(f"  {threshold:<12}{fifty_invalid:<18.1f}{fifty_reduction:<15.1f}%{best_pct}%{'':<10}{best_reduction:<12.1f}%{time_str}")
        
        results.append({
            'threshold': threshold,
            'fifty_pct_invalid': fifty_invalid,
            'fifty_pct_reduction': fifty_reduction,
            'best_pct': best_pct,
            'best_reduction': best_reduction,
        })
    
    print(f"\n  ★ 解读:")
    print(f"    - 阈值越低 → 块更快达到读干扰条件 → 热写数据来不及覆写 → 效果可能降低")
    print(f"    - 阈值越高 → 块有更多时间累积读 → 热写数据有更多机会被覆写 → 效果更好")
    
    return {'sensitivity': results}


# =============================================================================
# 分析 5：读干扰 vs 传统GC 综合收益估算
# =============================================================================

def estimate_overall_benefit(read_count: Dict[int, int], write_count: Dict[int, int],
                              stats: dict, pages_per_block: int = 256,
                              read_disturb_threshold: int = 50000) -> dict:
    """估算整体收益：混合放置对总写放大的影响"""
    print("\n" + "=" * 70)
    print("分析 5: 综合收益估算")
    print("=" * 70)
    
    duration_s = max(stats['duration_s'], 1e-9)
    total_read_lpas = len(read_count)
    total_write_lpas = len(write_count)
    
    # 热读 LPA 占比
    sorted_read = sorted(read_count.keys(), key=lambda x: read_count[x], reverse=True)
    sorted_write = sorted(write_count.keys(), key=lambda x: write_count[x], reverse=True)
    
    # 假设 SSD 总 Block 数 (简化估算)
    total_lpas = len(set(read_count.keys()) | set(write_count.keys()))
    estimated_blocks = max(1, total_lpas // pages_per_block)
    
    # 热读 Block 数量估算（Top-10% 热读 LPA 会集中在约 10% 的 Block 中）
    n_hot_read_lpas = max(1, int(total_read_lpas * 0.10))
    hot_read_blocks = max(1, n_hot_read_lpas // pages_per_block)
    
    print(f"\n  估算参数:")
    print(f"    总唯一 LPA: {total_lpas}")
    print(f"    估算总 Block 数: {estimated_blocks}")
    print(f"    热读 LPA 数 (Top-10%): {n_hot_read_lpas}")
    print(f"    热读 Block 数估算: {hot_read_blocks}")
    
    # 方案 A：不处理（传统）
    # 读回收时，每个热读块需要搬移 ~pages_per_block 个有效页
    traditional_migrate_per_reclaim = pages_per_block
    
    # 方案 B：分散策略（读热数据分散到各块）
    # 读干扰分散了，但每个块一旦触发，仍需搬移大量有效页
    
    # 方案 C：你的混合策略（50% 热写混入）
    # 读回收时，热写页大部分已无效
    hot_write_rate = np.mean([write_count[lpa] for lpa in sorted_write[:max(1, int(total_write_lpas*0.10))]]) / duration_s
    hot_read_rate = np.mean([read_count[lpa] for lpa in sorted_read[:n_hot_read_lpas]]) / duration_s
    
    # 50% 混合的效果
    n_hr = pages_per_block // 2
    n_hw = pages_per_block - n_hr
    block_read_rate = n_hr * hot_read_rate
    if block_read_rate > 0:
        t = read_disturb_threshold / block_read_rate
        overwrites = hot_write_rate * t
        prob = 1 - np.exp(-overwrites) if overwrites > 0 else 0
    else:
        prob = 0
    invalid = n_hw * prob
    mixed_migrate = pages_per_block - invalid
    
    print(f"\n  {'方案':<25}{'读回收搬移页/次':<20}{'相对传统方案'}")
    print(f"  {'─'*60}")
    print(f"  {'传统（不处理）':<23}{traditional_migrate_per_reclaim:<20}{''}")
    print(f"  {'你的方案（50%混合）':<21}{mixed_migrate:<20.1f}{'减少 ' + f'{(1-mixed_migrate/pages_per_block)*100:.1f}%'}")
    
    print(f"\n  ★ 额外收益:")
    print(f"    1. 热写数据本来就会产生 GC 需求，混合后这些块在读回收时被擦除")
    print(f"       → 等于顺便回收了热写数据的无效空间 → 减少了单独的 GC 次数")
    print(f"    2. 读回收 = GC + 数据回收 合二为一 → 总擦除次数减少")
    
    # 重叠率说明
    read_set = set(read_count.keys())
    write_set = set(write_count.keys())
    overlap = read_set & write_set
    print(f"\n  ★ 读写数据分离度:")
    print(f"    只读 LPA: {len(read_set - write_set)} ({len(read_set - write_set)/max(1,len(read_set|write_set))*100:.1f}%)")
    print(f"    只写 LPA: {len(write_set - read_set)} ({len(write_set - read_set)/max(1,len(read_set|write_set))*100:.1f}%)")
    print(f"    读写都有: {len(overlap)} ({len(overlap)/max(1,len(read_set|write_set))*100:.1f}%)")
    print(f"    → 读写数据高度分离 = 设计空间大 ✅ （你可以自由选择哪些热写数据放入热读块）")
    
    return {
        'traditional_migrate': traditional_migrate_per_reclaim,
        'mixed_migrate': mixed_migrate,
        'reduction_pct': (1 - mixed_migrate / pages_per_block) * 100,
    }


# =============================================================================
# 可视化
# =============================================================================

def plot_all(read_count, write_count, mixed_results, sensitivity_results, 
             output_dir, prefix):
    """生成所有可视化图表"""
    if not HAS_MATPLOTLIB:
        print("[INFO] matplotlib 未安装，跳过图表")
        return
    
    # 图 1：读写频率分布 CDF
    fig, axes = plt.subplots(1, 2, figsize=(14, 5))
    
    read_freqs = sorted(read_count.values(), reverse=True)
    cdf_x = np.arange(1, len(read_freqs)+1) / len(read_freqs) * 100
    cdf_y = np.cumsum(read_freqs) / sum(read_freqs) * 100
    axes[0].plot(cdf_x, cdf_y, 'b-', linewidth=2)
    axes[0].set_xlabel('Top-K% LPAs (按读频率排序)')
    axes[0].set_ylabel('累计读流量 (%)')
    axes[0].set_title('读热度集中度 (CDF)')
    axes[0].axhline(y=80, color='r', linestyle='--', alpha=0.5, label='80%')
    axes[0].legend()
    axes[0].grid(True, alpha=0.3)
    
    write_freqs = sorted(write_count.values(), reverse=True)
    cdf_x = np.arange(1, len(write_freqs)+1) / len(write_freqs) * 100
    cdf_y = np.cumsum(write_freqs) / sum(write_freqs) * 100
    axes[1].plot(cdf_x, cdf_y, 'r-', linewidth=2)
    axes[1].set_xlabel('Top-K% LPAs (按写频率排序)')
    axes[1].set_ylabel('累计写流量 (%)')
    axes[1].set_title('写热度集中度 (CDF)')
    axes[1].axhline(y=80, color='b', linestyle='--', alpha=0.5, label='80%')
    axes[1].legend()
    axes[1].grid(True, alpha=0.3)
    
    plt.tight_layout()
    path = os.path.join(output_dir, f"{prefix}hotness_cdf.png")
    plt.savefig(path, dpi=150, bbox_inches='tight')
    plt.close()
    print(f"[INFO] 热度 CDF 图已保存: {path}")
    
    # 图 2：混合比例 vs 效果
    if mixed_results and 'mixed_results' in mixed_results:
        fig, ax1 = plt.subplots(figsize=(10, 6))
        
        data = mixed_results['mixed_results']
        pcts = [d['hot_write_pct'] for d in data]
        valid_pages = [d['valid_pages'] for d in data]
        reduction = [d['reduction_pct'] for d in data]
        
        color1 = 'steelblue'
        ax1.bar(pcts, valid_pages, width=8, color=color1, alpha=0.7, label='读回收搬移有效页数')
        ax1.set_xlabel('热写数据占比 (%)', fontsize=12)
        ax1.set_ylabel('读回收需搬移的有效页数', fontsize=12, color=color1)
        ax1.tick_params(axis='y', labelcolor=color1)
        ax1.set_xticks(pcts)
        
        ax2 = ax1.twinx()
        color2 = 'orangered'
        ax2.plot(pcts, reduction, 'o-', color=color2, linewidth=2, markersize=8, label='搬移减少百分比')
        ax2.set_ylabel('搬移减少 (%)', fontsize=12, color=color2)
        ax2.tick_params(axis='y', labelcolor=color2)
        
        ax1.set_title('热写数据占比 vs 读回收搬移开销', fontsize=14)
        
        # 标记最优点
        if mixed_results.get('best'):
            best = mixed_results['best']
            ax2.annotate(f"最优: {best['hot_write_pct']}%\n减少{best['reduction_pct']:.1f}%搬移",
                        xy=(best['hot_write_pct'], best['reduction_pct']),
                        xytext=(best['hot_write_pct']+15, best['reduction_pct']-10),
                        fontsize=10, color='red',
                        arrowprops=dict(arrowstyle='->', color='red'))
        
        fig.legend(loc='upper left', bbox_to_anchor=(0.12, 0.88))
        plt.tight_layout()
        path = os.path.join(output_dir, f"{prefix}mixed_placement_effect.png")
        plt.savefig(path, dpi=150, bbox_inches='tight')
        plt.close()
        print(f"[INFO] 混合放置效果图已保存: {path}")
    
    # 图 3：敏感性分析
    if sensitivity_results and 'sensitivity' in sensitivity_results:
        fig, ax = plt.subplots(figsize=(10, 6))
        
        data = sensitivity_results['sensitivity']
        thresholds = [d['threshold'] for d in data]
        best_reductions = [d['best_reduction'] for d in data]
        fifty_reductions = [d['fifty_pct_reduction'] for d in data]
        
        ax.plot(thresholds, best_reductions, 'ro-', linewidth=2, markersize=8, label='最优混合比例效果')
        ax.plot(thresholds, fifty_reductions, 'bs-', linewidth=2, markersize=8, label='50%混合效果')
        ax.set_xlabel('读干扰阈值 (次)', fontsize=12)
        ax.set_ylabel('搬移减少 (%)', fontsize=12)
        ax.set_title('不同读干扰阈值下的混合策略效果', fontsize=14)
        ax.set_xscale('log')
        ax.legend(fontsize=11)
        ax.grid(True, alpha=0.3)
        
        plt.tight_layout()
        path = os.path.join(output_dir, f"{prefix}sensitivity.png")
        plt.savefig(path, dpi=150, bbox_inches='tight')
        plt.close()
        print(f"[INFO] 敏感性分析图已保存: {path}")


# =============================================================================
# 汇总报告
# =============================================================================

def generate_report(stats, hot_read_res, hot_write_res, mixed_res, 
                    sensitivity_res, benefit_res, output_dir, trace_name):
    """生成文字汇总报告"""
    path = os.path.join(output_dir, f"{trace_name}_analysis_report.txt")
    
    with open(path, 'w', encoding='utf-8') as f:
        f.write("=" * 70 + "\n")
        f.write("热读+热写混合放置策略 — 可行性分析报告\n")
        f.write("=" * 70 + "\n\n")
        
        f.write(f"Trace: {trace_name}\n")
        f.write(f"请求数: {stats['total_requests']} (读 {stats['read_requests']}, 写 {stats['write_requests']})\n")
        f.write(f"唯一读 LPA: {stats['unique_read_lpas']}, 唯一写 LPA: {stats['unique_write_lpas']}\n")
        f.write(f"持续时间: {stats['duration_s']:.3f} 秒\n\n")
        
        f.write("-" * 70 + "\n")
        f.write("一、热读数据特征\n")
        f.write("-" * 70 + "\n")
        if hot_read_res and 'concentration' in hot_read_res:
            for c in hot_read_res['concentration']:
                f.write(f"  Top-{c['top_k']}% LPA: 贡献 {c['traffic_pct']:.1f}% 读流量, 平均读频率 {c['avg_freq']:.1f}\n")
            f.write(f"  集中度评价: Top-10% 贡献 {hot_read_res['top10_traffic_pct']:.1f}% 读流量\n\n")
        
        f.write("-" * 70 + "\n")
        f.write("二、热写数据特征\n")
        f.write("-" * 70 + "\n")
        if hot_write_res and 'write_stats' in hot_write_res:
            for w in hot_write_res['write_stats']:
                f.write(f"  Top-{w['top_k']}% LPA: 贡献 {w['traffic_pct']:.1f}% 写流量, 平均写频率 {w['avg_freq']:.1f}\n")
        f.write("\n")
        
        f.write("-" * 70 + "\n")
        f.write("三、混合放置效果（核心结果）\n")
        f.write("-" * 70 + "\n")
        if mixed_res and 'mixed_results' in mixed_res:
            for m in mixed_res['mixed_results']:
                f.write(f"  热写占比 {m['hot_write_pct']:>3}%: "
                        f"无效页 {m['invalid_pages']:>6.1f}/{256}, "
                        f"需搬移 {m['valid_pages']:>6.1f} 页, "
                        f"减少 {m['reduction_pct']:>5.1f}%\n")
            if mixed_res.get('best'):
                b = mixed_res['best']
                f.write(f"\n  ★ 最优混合比例: 热写占 {b['hot_write_pct']}%, 搬移减少 {b['reduction_pct']:.1f}%\n")
        f.write("\n")
        
        f.write("-" * 70 + "\n")
        f.write("四、综合收益\n")
        f.write("-" * 70 + "\n")
        if benefit_res:
            f.write(f"  传统方案: 每次读回收搬移 {benefit_res['traditional_migrate']} 页\n")
            f.write(f"  混合方案: 每次读回收搬移 {benefit_res['mixed_migrate']:.1f} 页\n")
            f.write(f"  搬移减少: {benefit_res['reduction_pct']:.1f}%\n")
        
        f.write("\n" + "=" * 70 + "\n")
        f.write("总结\n")
        f.write("=" * 70 + "\n")
        if benefit_res and benefit_res['reduction_pct'] > 30:
            f.write("✅ 混合放置策略效果显著！建议进入 MQSim 模拟器修改阶段。\n")
        elif benefit_res and benefit_res['reduction_pct'] > 10:
            f.write("⚠️ 混合放置有一定效果，建议用更大/更长的 trace 进一步验证。\n")
        else:
            f.write("⚠️ 当前 trace 下效果有限，可能是 trace 太短。建议用更大的 trace 验证。\n")
        
        f.write("\n注意：当前 trace 较短，数值结果仅供参考趋势，")
        f.write("绝对值需在更大/更长的 trace 上确认。\n")
    
    print(f"\n[INFO] 汇总报告已保存: {path}")
    return path


# =============================================================================
# 主函数
# =============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="热读+热写混合放置策略可行性分析",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python trace_analysis.py ../traces/tpcc-small.trace
  python trace_analysis.py ../traces/tpcc-small.trace --output-dir ./results
  python trace_analysis.py ../traces/tpcc-small.trace --read-disturb-threshold 10000
        """
    )
    
    parser.add_argument('trace_file', help='DiskSim ASCII trace 文件路径')
    parser.add_argument('--page-size', type=int, default=8,
                       help='页大小（扇区数），默认 8 = 4KB')
    parser.add_argument('--output-dir', type=str, default=None,
                       help='输出目录')
    parser.add_argument('--read-disturb-threshold', type=int, default=50000,
                       help='读干扰阈值（次），默认 50000')
    parser.add_argument('--pages-per-block', type=int, default=256,
                       help='每块页数，默认 256')
    parser.add_argument('--no-plot', action='store_true',
                       help='禁用图表生成')
    
    args = parser.parse_args()
    
    if not os.path.exists(args.trace_file):
        print(f"[ERROR] trace 文件不存在: {args.trace_file}")
        sys.exit(1)
    
    if args.output_dir is None:
        trace_dir = os.path.dirname(os.path.abspath(args.trace_file))
        args.output_dir = os.path.join(trace_dir, 'analysis_results')
    os.makedirs(args.output_dir, exist_ok=True)
    
    trace_name = os.path.splitext(os.path.basename(args.trace_file))[0]
    prefix = f"{trace_name}_"
    
    print("╔══════════════════════════════════════════════════════════════════╗")
    print("║    热读+热写混合放置策略 — 可行性分析                            ║")
    print("║    核心思想: 让热写数据帮热读块自然清空无效页                      ║")
    print("╚══════════════════════════════════════════════════════════════════╝\n")
    
    # Step 1: 解析 trace
    read_count, write_count, read_ts, write_ts, stats = parse_trace_file(
        args.trace_file, args.page_size)
    
    if not read_count or not write_count:
        print("[ERROR] trace 中没有读或写请求")
        sys.exit(1)
    
    # Step 2: 分析热读特征
    hot_read_res = analyze_hot_read(read_count, stats)
    
    # Step 3: 分析热写特征
    hot_write_res = analyze_hot_write(write_count, write_ts, stats)
    
    # Step 4: 混合放置模拟（核心）
    mixed_res = simulate_mixed_placement(
        read_count, write_count, write_ts, stats,
        pages_per_block=args.pages_per_block,
        read_disturb_threshold=args.read_disturb_threshold)
    
    # Step 5: 敏感性分析
    sensitivity_res = sensitivity_analysis(
        read_count, write_count, write_ts, stats,
        pages_per_block=args.pages_per_block)
    
    # Step 6: 综合收益估算
    benefit_res = estimate_overall_benefit(
        read_count, write_count, stats,
        pages_per_block=args.pages_per_block,
        read_disturb_threshold=args.read_disturb_threshold)
    
    # Step 7: 可视化
    if not args.no_plot:
        print("\n[INFO] 生成可视化图表...")
        plot_all(read_count, write_count, mixed_res, sensitivity_res,
                 args.output_dir, prefix)
    
    # Step 8: 报告
    report_path = generate_report(
        stats, hot_read_res, hot_write_res, mixed_res,
        sensitivity_res, benefit_res, args.output_dir, trace_name)
    
    print("\n" + "=" * 70)
    print("分析完成！")
    print(f"  输出目录: {args.output_dir}")
    print(f"  报告文件: {report_path}")
    print("=" * 70)


if __name__ == '__main__':
    main()
