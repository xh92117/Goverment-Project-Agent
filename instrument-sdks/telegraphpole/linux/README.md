# TelegraphPole SDK 使用说明（Linux 版）

本文档面向**最终用户**，说明 SDK 交付包内各文件用途、运行时依赖，以及如何用
`demo` 配合数据文件（`1.bin` / `1.oac3`）完成测试，并给出二次开发集成示例。

---

## 1. 交付文件说明

| 文件 | 用途 | 是否必需 |
|---|---|---|
| `libTelegraphPole.so` | 电杆数据分析核心库（动态链接库） | ✅ 必需 |
| `TelegraphPole.h` | 对外接口头文件，二次开发编译时使用 | ✅ 必需（仅开发时） |
| `TelegraphPole.lic` | 授权文件，**必须与 `.so` 同目录** | ✅ 必需 |
| `demo` | 控制台测试程序（自测用） | 可选 |
| `1.bin` / `1.oac3` | 示例数据文件（`.oac3` 元数据 + `.bin` 波形） | 测试用 |

> `.lic` 授权文件由厂商按客户机器码单独签发，每台客户机一份，不可跨机拷贝使用。

## 2. 运行时依赖

库仅依赖系统自带的标准库 + **OpenSSL（libcrypto）**。

| 依赖 | 说明 |
|---|---|
| OpenSSL `libcrypto` | Ubuntu/Debian 通常自带 `libssl3`；精简系统/容器需补装 |
| glibc | 需不低于编译该库时的版本 |
| CPU 架构 | `.so` 需与客户机一致（x86-64 或 ARM） |

**检查方法：**

```bash
# 1) 架构
uname -m                          # 应为 x86_64（与交付包一致）

# 2) 库能否正常加载、缺不缺依赖（无 "not found" 即正常）
ldd libTelegraphPole.so

# 3) glibc 版本（若报 GLIBC_XXX not found 即版本过低）
ldd --version | head -1
```

**补装 libcrypto**（仅当 `ldd` 显示缺失）：

```bash
sudo apt install -y libssl3        # Ubuntu 22.04+
# 老版本：sudo apt install -y libssl1.1
```

## 3. 快速测试（demo + 数据文件）

把以下文件放到**同一目录**：

```
test/
├── demo
├── libTelegraphPole.so
├── TelegraphPole.lic
├── 1.bin
└── 1.oac3
```

```bash
cd test
chmod +x demo
./demo
```

程序交互流程：

1. 提示输入数据文件路径（**不带后缀**）；
2. 因为数据文件就在当前目录，直接输入 `1`（或 `./1`）回车；
3. 程序先校验授权，通过后自动读取 `1.oac3` + `1.bin` 并分析；
4. 输出 JSON 分析结果；
5. 输入 `exit` 退出。

成功时输出形如：

```
File opened successfully.

 ----- Process completed -----
{ "status": ..., "data": ... }
```

若提示「未授权」并打印机器码，说明 `.lic` 不在 `.so` 同目录、机器码不匹配或已过期，请联系厂商重新签发。

## 4. 二次开发集成

### 4.1 接口一览（`TelegraphPole.h`）

```cpp
class TelegraphPole {
public:
    bool        Authorize();                          // 校验授权，一次即可
    std::string GetMachineCode();                     // 本机机器码（申请授权用）
    bool        OpenFile(const std::string& filename);// 打开数据（不含后缀）
    void        GetJsonResult(std::string& json);     // 取 JSON 分析结果
    void        SetPoleInfo(int iElecPoleInfo, float fDesignL, float fOutL, float fMark3);
};
```

### 4.2 最小示例

```cpp
// main.cpp
#include "TelegraphPole.h"
#include <iostream>

int main() {
    TelegraphPole lib;
    if (!lib.Authorize()) {
        std::cerr << "未授权，机器码：" << lib.GetMachineCode() << std::endl;
        return 1;
    }
    if (!lib.OpenFile("1")) {                 // 读取 1.oac3 与 1.bin
        std::cerr << "打开数据文件失败" << std::endl;
        return 1;
    }
    std::string json;
    lib.GetJsonResult(json);
    std::cout << json << std::endl;
    return 0;
}
```

### 4.3 编译链接

假设目录结构：

```
myapp/
├── main.cpp
├── include/TelegraphPole.h
└── lib/libTelegraphPole.so
```

```bash
g++ -std=c++17 main.cpp -I include -L lib -lTelegraphPole \
    -Wl,-rpath,'$ORIGIN/lib' -o myapp
```

- `-I include`：指定头文件目录；
- `-L lib -lTelegraphPole`：指定库目录与库名（`libTelegraphPole.so` → `-lTelegraphPole`）；
- `-Wl,-rpath,'$ORIGIN/lib'`：让程序运行时在**自身目录的 `lib/`** 下查找 `.so`，免去设置 `LD_LIBRARY_PATH`。

运行：

```bash
./myapp
```

> ⚠️ `TelegraphPole.lic` 必须与 `libTelegraphPole.so` 同目录（程序据此定位授权文件），
> 与你的可执行程序位置无关。

## 5. 常见问题

**Q1：`error while loading shared libraries: libTelegraphPole.so`？**
未找到库。用 `-rpath`（见 4.3）或临时 `export LD_LIBRARY_PATH=/path/to/lib`。

**Q2：提示「未授权」？**
`.lic` 未放对位置 / 机器码不符 / 已过期。确认 `.lic` 在 `.so` 同目录，且是**本机**签发的。

**Q3：`ldd` 显示 `libcrypto.so.x => not found`？**
补装 OpenSSL 运行库：`sudo apt install libssl3`（见第 2 节）。

**Q4：`GLIBC_xxx not found`？**
客户机 glibc 比编译机旧。请厂商在更老版本发行版上重编，或客户升级系统。

**Q5：中文路径打不开？**
Linux 下按 UTF-8 处理，中文路径直接可用；确保终端/文件系统编码为 UTF-8。
