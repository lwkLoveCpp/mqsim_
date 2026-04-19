# MQSim 代码修改方案：读干扰模拟 + 热数据聚合策略

## 概述

本文档详细描述了如何在 MQSim 基础上实现两个核心功能：
1. **读干扰（Read Disturb）模拟与读回收（Read Reclaim）机制**
2. **热读+热写数据聚合分配策略（Hot Aggregation Write Frontier）**

---

## 一、修改文件清单

| 文件 | 修改类型 | 说明 |
|------|---------|------|
| `src/ssd/Flash_Block_Manager_Base.h` | **修改** | Block 结构添加读干扰字段；PlaneBookKeepingType 添加 Hot_wf |
| `src/ssd/Flash_Block_Manager_Base.cpp` | **修改** | 初始化新字段；Hot_wf 的分配和释放 |
| `src/ssd/Flash_Block_Manager.h` | **修改** | 添加新的分配函数声明 |
| `src/ssd/Flash_Block_Manager.cpp` | **修改** | 实现热数据写前沿分配逻辑 |
| `src/ssd/GC_and_WL_Unit_Base.h` | **修改** | 添加读回收相关函数声明 |
| `src/ssd/GC_and_WL_Unit_Base.cpp` | **修改** | 实现读回收触发、GC 安全检查更新 |
| `src/ssd/GC_and_WL_Unit_Page_Level.h` | **修改** | 添加读回收函数声明 |
| `src/ssd/GC_and_WL_Unit_Page_Level.cpp` | **修改** | 实现读回收逻辑 |
| `src/ssd/Address_Mapping_Unit_Page_Level.h` | **修改** | 添加热度表和热数据分配入口 |
| `src/ssd/Address_Mapping_Unit_Page_Level.cpp` | **修改** | 实现热度判定和分配路由 |
| `src/ssd/Stats.h` | **修改** | 添加读回收统计计数器 |
| `src/ssd/Stats.cpp` | **修改** | 初始化和输出新统计信息 |
| `src/exec/SSD_Device.cpp` | **修改** | 添加读干扰阈值配置参数 |
| `src/ssd/NVM_PHY_ONFI_NVDDR2.cpp` | **修改** | 在读完成回调中递增块读计数 |
| `ssdconfig.xml` | **修改** | 添加读干扰相关配置项 |

---

## 二、修改 1：Block 级别添加读干扰计数

### 2.1 `Flash_Block_Manager_Base.h` — Block_Pool_Slot_Type

```cpp
// 在 class Block_Pool_Slot_Type 中添加以下字段:

class Block_Pool_Slot_Type
{
public:
    // ... 已有字段 ...
    flash_block_ID_type BlockID;
    flash_page_ID_type Current_page_write_index;
    Block_Service_Status Current_status;
    unsigned int Invalid_page_count;
    unsigned int Erase_count;
    // ...

    // ===== 新增：读干扰相关 =====
    unsigned int Read_count;              // 块累计被读次数（擦除后归零）
    bool Needs_read_reclaim;              // 是否标记为需要读回收

    // ===== 新增：数据热度标记 =====
    bool Is_hot_block;                    // 是否是热数据聚合块
    
    void Erase();  // 已有，需要修改
};
```

### 2.2 `Flash_Block_Manager_Base.h` — PlaneBookKeepingType

```cpp
class PlaneBookKeepingType
{
public:
    // ... 已有字段 ...
    Block_Pool_Slot_Type** Data_wf, ** GC_wf;
    Block_Pool_Slot_Type** Translation_wf;

    // ===== 新增：热数据写前沿 =====
    Block_Pool_Slot_Type** Hot_wf;   // 热读+热写数据的写前沿（按 stream_id 索引）

    // ... 其余不变 ...
};
```

### 2.3 `Flash_Block_Manager_Base.cpp` — 初始化

```cpp
// 在构造函数的初始化循环中，添加 Hot_wf 的分配：

// 已有：
plane_manager[...].Data_wf = new Block_Pool_Slot_Type*[total_concurrent_streams_no];
plane_manager[...].Translation_wf = new Block_Pool_Slot_Type*[total_concurrent_streams_no];
plane_manager[...].GC_wf = new Block_Pool_Slot_Type*[total_concurrent_streams_no];

// 新增：
plane_manager[...].Hot_wf = new Block_Pool_Slot_Type*[total_concurrent_streams_no];

for (stream_cntr = 0; stream_cntr < total_concurrent_streams_no; stream_cntr++) {
    // 已有：
    plane_manager[...].Data_wf[stream_cntr] = plane_manager[...].Get_a_free_block(stream_cntr, false);
    // ...

    // 新增：
    plane_manager[...].Hot_wf[stream_cntr] = plane_manager[...].Get_a_free_block(stream_cntr, false);
    plane_manager[...].Hot_wf[stream_cntr]->Is_hot_block = true;
}

// 在 Block 初始化循环中添加：
plane_manager[...].Blocks[blockID].Read_count = 0;
plane_manager[...].Blocks[blockID].Needs_read_reclaim = false;
plane_manager[...].Blocks[blockID].Is_hot_block = false;
```

### 2.4 `Block_Pool_Slot_Type::Erase()` — 修改

```cpp
void Block_Pool_Slot_Type::Erase()
{
    Current_page_write_index = 0;
    Invalid_page_count = 0;
    Erase_count++;
    for (unsigned int i = 0; i < Block_Pool_Slot_Type::Page_vector_size; i++) {
        Invalid_page_bitmap[i] = All_VALID_PAGE;
    }
    Stream_id = NO_STREAM;
    Holds_mapping_data = false;
    Erase_transaction = NULL;

    // ===== 新增 =====
    Read_count = 0;                // 擦除后读计数归零
    Needs_read_reclaim = false;    // 清除读回收标记
    Is_hot_block = false;          // 清除热块标记
}
```

---

## 三、修改 2：Flash_Block_Manager 添加热数据分配

### 3.1 `Flash_Block_Manager.h`

```cpp
class Flash_Block_Manager : public Flash_Block_Manager_Base
{
public:
    // ... 已有函数 ...

    // ===== 新增：热数据分配 =====
    void Allocate_block_and_page_in_plane_for_hot_write(
        const stream_id_type stream_id, 
        NVM::FlashMemory::Physical_Page_Address& address);
};
```

### 3.2 `Flash_Block_Manager.cpp` — 新增函数

```cpp
void Flash_Block_Manager::Allocate_block_and_page_in_plane_for_hot_write(
    const stream_id_type stream_id, 
    NVM::FlashMemory::Physical_Page_Address& page_address)
{
    PlaneBookKeepingType *plane_record = &plane_manager[page_address.ChannelID]
        [page_address.ChipID][page_address.DieID][page_address.PlaneID];
    
    plane_record->Valid_pages_count++;
    plane_record->Free_pages_count--;
    
    // 使用 Hot_wf 写前沿
    page_address.BlockID = plane_record->Hot_wf[stream_id]->BlockID;
    page_address.PageID = plane_record->Hot_wf[stream_id]->Current_page_write_index++;
    program_transaction_issued(page_address);

    // 当前热写前沿块写满
    if (plane_record->Hot_wf[stream_id]->Current_page_write_index == pages_no_per_block) {
        // 分配新的热写前沿块
        plane_record->Hot_wf[stream_id] = plane_record->Get_a_free_block(stream_id, false);
        plane_record->Hot_wf[stream_id]->Is_hot_block = true;  // 标记为热块
        gc_and_wl_unit->Check_gc_required(plane_record->Get_free_block_pool_size(), page_address);
    }
    
    plane_record->Check_bookkeeping_correctness(page_address);
}
```

---

## 四、修改 3：读干扰计数与读回收触发

### 4.1 读操作完成后递增读计数

**关键位置**：`GC_and_WL_Unit_Base.cpp` 中的 `handle_transaction_serviced_signal_from_PHY`

这个静态函数在每个 flash 事务完成后被调用。我们需要在读事务完成时递增对应块的读计数。

```cpp
// 在 GC_and_WL_Unit_Base.cpp 的 handle_transaction_serviced_signal_from_PHY 函数中，
// 找到处理读事务完成的分支，添加：

void GC_and_WL_Unit_Base::handle_transaction_serviced_signal_from_PHY(
    NVM_Transaction_Flash* transaction)
{
    // ... 已有的 erase 完成处理代码 ...

    // ===== 新增：读事务完成后，递增块的读计数 =====
    if (transaction->Type == Transaction_Type::READ) {
        PlaneBookKeepingType* pbke = &(_my_instance->block_manager->plane_manager
            [transaction->Address.ChannelID][transaction->Address.ChipID]
            [transaction->Address.DieID][transaction->Address.PlaneID]);
        
        Block_Pool_Slot_Type* block = &pbke->Blocks[transaction->Address.BlockID];
        block->Read_count++;
        
        // 检查是否达到读干扰阈值
        if (block->Read_count >= _my_instance->read_disturb_threshold 
            && !block->Needs_read_reclaim
            && !block->Has_ongoing_gc_wl) {
            block->Needs_read_reclaim = true;
            _my_instance->Check_read_reclaim_required(
                pbke->Get_free_block_pool_size(), transaction->Address);
        }
    }
    
    // ... 已有代码继续 ...
}
```

### 4.2 `GC_and_WL_Unit_Base.h` — 添加读回收相关

```cpp
class GC_and_WL_Unit_Base : public MQSimEngine::Sim_Object
{
public:
    // ... 已有 ...

    // ===== 新增 =====
    unsigned int read_disturb_threshold;  // 读干扰阈值（配置参数）
    
    virtual void Check_read_reclaim_required(
        const unsigned int free_block_pool_size,
        const NVM::FlashMemory::Physical_Page_Address& plane_address) = 0;

protected:
    // ===== 新增统计 =====
    static unsigned int Total_read_reclaim_executions;
    static unsigned int Total_page_movements_for_read_reclaim;
};
```

### 4.3 `GC_and_WL_Unit_Page_Level.cpp` — 实现读回收

```cpp
void GC_and_WL_Unit_Page_Level::Check_read_reclaim_required(
    const unsigned int free_block_pool_size,
    const NVM::FlashMemory::Physical_Page_Address& plane_address)
{
    PlaneBookKeepingType* pbke = block_manager->Get_plane_bookkeeping_entry(plane_address);
    
    // 检查是否有空间执行读回收
    if (pbke->Ongoing_erase_operations.size() >= max_ongoing_gc_reqs_per_plane) {
        return;
    }
    
    // 找到需要读回收的块（Read_count 最高且标记了 Needs_read_reclaim 的块）
    flash_block_ID_type reclaim_block_id = INVALID_BLOCK_ID;
    unsigned int max_read_count = 0;
    
    for (flash_block_ID_type block_id = 0; block_id < block_no_per_plane; block_id++) {
        if (pbke->Blocks[block_id].Needs_read_reclaim
            && pbke->Blocks[block_id].Read_count > max_read_count
            && pbke->Blocks[block_id].Current_page_write_index == pages_no_per_block  // 必须是满块
            && is_safe_gc_wl_candidate(pbke, block_id)) {
            max_read_count = pbke->Blocks[block_id].Read_count;
            reclaim_block_id = block_id;
        }
    }
    
    if (reclaim_block_id == INVALID_BLOCK_ID) {
        return;
    }
    
    // 执行读回收（逻辑与 GC 基本相同：读有效页 → 写新位置 → 擦除旧块）
    NVM::FlashMemory::Physical_Page_Address reclaim_address(plane_address);
    reclaim_address.BlockID = reclaim_block_id;
    Block_Pool_Slot_Type* block = &pbke->Blocks[reclaim_block_id];
    
    if (block->Invalid_page_count == 0) {
        // 没有无效页，仍然需要搬移所有有效页（最坏情况）
    }
    
    // 锁定块
    block_manager->GC_WL_started(reclaim_address);
    pbke->Ongoing_erase_operations.insert(reclaim_block_id);
    address_mapping_unit->Set_barrier_for_accessing_physical_block(reclaim_address);
    
    if (block_manager->Can_execute_gc_wl(reclaim_address)) {
        Total_read_reclaim_executions++;  // 统计
        tsu->Prepare_for_transaction_submit();
        
        NVM_Transaction_Flash_ER* erase_tr = new NVM_Transaction_Flash_ER(
            Transaction_Source_Type::GC_WL, block->Stream_id, reclaim_address);
        
        // 搬移有效页
        unsigned int valid_page_count = block->Current_page_write_index - block->Invalid_page_count;
        if (valid_page_count > 0) {
            for (flash_page_ID_type pageID = 0; pageID < block->Current_page_write_index; pageID++) {
                if (block_manager->Is_page_valid(block, pageID)) {
                    Total_page_movements_for_read_reclaim++;  // 统计
                    reclaim_address.PageID = pageID;
                    
                    NVM_Transaction_Flash_RD* gc_read = new NVM_Transaction_Flash_RD(
                        Transaction_Source_Type::GC_WL, block->Stream_id, 
                        sector_no_per_page * SECTOR_SIZE_IN_BYTE,
                        NO_LPA, address_mapping_unit->Convert_address_to_ppa(reclaim_address), 
                        reclaim_address, NULL, 0, NULL, 0, INVALID_TIME_STAMP);
                    
                    NVM_Transaction_Flash_WR* gc_write = new NVM_Transaction_Flash_WR(
                        Transaction_Source_Type::GC_WL, block->Stream_id, 
                        sector_no_per_page * SECTOR_SIZE_IN_BYTE,
                        NO_LPA, NO_PPA, reclaim_address, NULL, 0, gc_read, 0, INVALID_TIME_STAMP);
                    gc_write->ExecutionMode = WriteExecutionModeType::SIMPLE;
                    gc_write->RelatedErase = erase_tr;
                    gc_read->RelatedWrite = gc_write;
                    
                    tsu->Submit_transaction(gc_read);
                    erase_tr->Page_movement_activities.push_back(gc_write);
                }
            }
        }
        
        block->Erase_transaction = erase_tr;
        tsu->Submit_transaction(erase_tr);
        tsu->Schedule();
    }
}
```

---

## 五、修改 4：热度识别与分配路由

### 5.1 热度表设计

在 `Address_Mapping_Unit_Page_Level` 中添加一个简单的 LPA 热度跟踪表：

```cpp
// Address_Mapping_Unit_Page_Level.h 中添加：

#include <unordered_map>

// 简单的 LPA 热度跟踪器
class LPA_Hotness_Tracker
{
public:
    LPA_Hotness_Tracker(unsigned int decay_period = 10000, 
                        unsigned int hot_read_threshold = 5,
                        unsigned int hot_write_threshold = 3);
    
    void Record_read(LPA_type lpa);
    void Record_write(LPA_type lpa);
    bool Is_hot_read_and_write(LPA_type lpa) const;
    void Decay();  // 周期性衰减计数器
    
private:
    struct HotnessEntry {
        unsigned int read_count = 0;
        unsigned int write_count = 0;
    };
    
    std::unordered_map<LPA_type, HotnessEntry> hotness_table;
    unsigned int decay_period;           // 多少次操作后衰减一次
    unsigned int operation_count;        // 操作计数器
    unsigned int hot_read_threshold;     // 读热度阈值
    unsigned int hot_write_threshold;    // 写热度阈值
};
```

### 5.2 热度跟踪器实现

```cpp
// 新建文件: src/ssd/LPA_Hotness_Tracker.cpp

LPA_Hotness_Tracker::LPA_Hotness_Tracker(
    unsigned int decay_period, 
    unsigned int hot_read_threshold,
    unsigned int hot_write_threshold)
    : decay_period(decay_period), operation_count(0),
      hot_read_threshold(hot_read_threshold),
      hot_write_threshold(hot_write_threshold)
{}

void LPA_Hotness_Tracker::Record_read(LPA_type lpa)
{
    hotness_table[lpa].read_count++;
    operation_count++;
    if (operation_count >= decay_period) {
        Decay();
        operation_count = 0;
    }
}

void LPA_Hotness_Tracker::Record_write(LPA_type lpa)
{
    hotness_table[lpa].write_count++;
    operation_count++;
    if (operation_count >= decay_period) {
        Decay();
        operation_count = 0;
    }
}

bool LPA_Hotness_Tracker::Is_hot_read_and_write(LPA_type lpa) const
{
    auto it = hotness_table.find(lpa);
    if (it == hotness_table.end()) return false;
    return it->second.read_count >= hot_read_threshold 
        && it->second.write_count >= hot_write_threshold;
}

void LPA_Hotness_Tracker::Decay()
{
    // 所有计数器减半（指数衰减）
    auto it = hotness_table.begin();
    while (it != hotness_table.end()) {
        it->second.read_count >>= 1;   // 除以 2
        it->second.write_count >>= 1;  // 除以 2
        if (it->second.read_count == 0 && it->second.write_count == 0) {
            it = hotness_table.erase(it);  // 清理冷数据条目，节省内存
        } else {
            ++it;
        }
    }
}
```

### 5.3 修改写分配路由

在 `Address_Mapping_Unit_Page_Level` 中修改 `allocate_page_in_plane_for_user_write`：

```cpp
void Address_Mapping_Unit_Page_Level::allocate_page_in_plane_for_user_write(
    NVM_Transaction_Flash_WR* transaction, bool is_for_gc)
{
    // ===== 新增：热度判定 =====
    if (!is_for_gc && hotness_tracker->Is_hot_read_and_write(transaction->LPA)) {
        // 热读+热写 LPA → 分配到 Hot_wf
        block_manager->Allocate_block_and_page_in_plane_for_hot_write(
            transaction->Stream_id, transaction->Address);
    } else {
        // 普通数据 → 分配到 Data_wf（原始逻辑）
        block_manager->Allocate_block_and_page_in_plane_for_user_write(
            transaction->Stream_id, transaction->Address);
    }
    
    // ===== 新增：记录写热度 =====
    hotness_tracker->Record_write(transaction->LPA);
    
    // ... 原有的 mapping 更新逻辑继续 ...
}
```

同时需要在读路径中记录读热度：

```cpp
// 在 Translate_lpa_to_ppa_and_dispatch 中处理读事务时添加：
if (transaction->Type == Transaction_Type::READ) {
    hotness_tracker->Record_read(((NVM_Transaction_Flash_RD*)transaction)->LPA);
}
```

---

## 六、修改 5：GC 安全检查更新

在 `is_safe_gc_wl_candidate` 中添加对 Hot_wf 的检查：

```cpp
bool GC_and_WL_Unit_Base::is_safe_gc_wl_candidate(
    const PlaneBookKeepingType* plane_record, 
    const flash_block_ID_type gc_wl_candidate_block_id)
{
    for (unsigned int stream_id = 0; 
         stream_id < address_mapping_unit->Get_no_of_input_streams(); stream_id++) {
        if ((&plane_record->Blocks[gc_wl_candidate_block_id]) == plane_record->Data_wf[stream_id]
            || (&plane_record->Blocks[gc_wl_candidate_block_id]) == plane_record->Translation_wf[stream_id]
            || (&plane_record->Blocks[gc_wl_candidate_block_id]) == plane_record->GC_wf[stream_id]
            // ===== 新增 =====
            || (&plane_record->Blocks[gc_wl_candidate_block_id]) == plane_record->Hot_wf[stream_id]) {
            return false;
        }
    }
    // ... 其余检查不变 ...
}
```

---

## 七、修改 6：统计输出

### 7.1 `Stats.h`

```cpp
// 添加读回收统计
class Stats {
public:
    // ... 已有 ...
    static unsigned int Total_gc_executions;
    static unsigned int Total_page_movements_for_gc;
    
    // ===== 新增 =====
    static unsigned int Total_read_reclaim_executions;
    static unsigned int Total_page_movements_for_read_reclaim;
    static unsigned int Total_hot_write_allocations;   // 热写前沿分配次数
    static unsigned int Total_cold_write_allocations;  // 冷写前沿分配次数
};
```

---

## 八、配置参数

在 `ssdconfig.xml` 中添加：

```xml
<!-- 读干扰相关配置 -->
<Read_Disturb_Threshold>50000</Read_Disturb_Threshold>

<!-- 热数据聚合策略配置 -->
<Hot_Data_Aggregation_Enabled>true</Hot_Data_Aggregation_Enabled>
<Hotness_Decay_Period>10000</Hotness_Decay_Period>
<Hot_Read_Threshold>5</Hot_Read_Threshold>
<Hot_Write_Threshold>3</Hot_Write_Threshold>
```

---

## 九、实验方案代码修改的编译验证

修改 Makefile 添加新文件（如果新建了 `LPA_Hotness_Tracker.cpp`）：

```makefile
# 在 Makefile 的源文件列表中添加：
SOURCES += src/ssd/LPA_Hotness_Tracker.cpp
```

---

## 十、三组对比实验的实现方式

| 策略 | 实现方式 |
|------|---------|
| **Baseline** | `Hot_Data_Aggregation_Enabled = false`，`Read_Disturb_Threshold = 9999999`（相当于禁用） |
| **Spread** | `Hot_Data_Aggregation_Enabled = false`，`Read_Disturb_Threshold = 50000`，默认分配 |
| **Aggregate（你的）** | `Hot_Data_Aggregation_Enabled = true`，`Read_Disturb_Threshold = 50000` |

---

## 十一、修改流程图

```
用户写请求到达
      │
      ▼
Translate_lpa_to_ppa_and_dispatch()
      │
      ▼
allocate_page_in_plane_for_user_write()
      │
      ├── hotness_tracker->Record_write(LPA)
      │
      ├── Is_hot_read_and_write(LPA)?
      │        │                    │
      │       YES                  NO
      │        │                    │
      │        ▼                    ▼
      │   Hot_wf[stream]       Data_wf[stream]    ← 核心分流点
      │   (热聚合块)            (普通块)
      │        │                    │
      │        ▼                    ▼
      │   Block 写满？          Block 写满？
      │   └─ Get_a_free_block   └─ Get_a_free_block
      │      └─ Check_gc          └─ Check_gc
      │
      ▼
用户读请求到达
      │
      ├── hotness_tracker->Record_read(LPA)
      │
      ▼
读事务完成 (handle_transaction_serviced_signal_from_PHY)
      │
      ├── block->Read_count++
      │
      ├── Read_count >= read_disturb_threshold?
      │        │                    │
      │       YES                  NO
      │        │                    │
      │        ▼                    │
      │   标记 Needs_read_reclaim   │
      │        │                    │
      │        ▼                    │
      │   Check_read_reclaim_required()
      │        │
      │        ▼
      │   选择读计数最高的满块
      │        │
      │        ▼
      │   读有效页 → 写新位置 → 擦除旧块
      │   （热聚合块的有效页更少 → 搬移更少 → WAF 更低！）
```

---

## 十二、建议的实施顺序

```
Week 1: 修改 1-2（Block 字段 + Hot_wf 写前沿）
        编译通过，不改变行为（Hot_wf 分配但不使用）

Week 2: 修改 3（读干扰计数 + 读回收）
        只添加 Spread 基线功能，验证读回收正确性

Week 3: 修改 4-5（热度跟踪 + 分配路由 + GC 安全检查）
        完整实现 Aggregate 策略

Week 4: 修改 6 + 实验
        添加统计输出，运行三组对比实验
```

---

## 十三、调试建议

1. **先在小规模配置下测试**：减少 `Block_No_Per_Plane` 到 32，`Page_No_Per_Block` 到 16，`Read_Disturb_Threshold` 到 100
2. **添加断言检查**：在 Hot_wf 分配后检查 `Is_hot_block` 标记是否正确
3. **日志输出**：在关键路径（读回收触发、热度判定、Hot_wf 分配）添加 `PRINT_MESSAGE` 日志
4. **逐步验证**：先验证 Spread 策略正确，再验证 Aggregate 策略
