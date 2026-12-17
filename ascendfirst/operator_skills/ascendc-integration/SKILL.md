---
name: ascendc-integration
description: 构建并交付 Ascend C 工程，接通 kernel 直调、算子注册、ACLNN、GE 或 PyTorch，定位构建和运行时分派问题。
---

# Ascend C 构建、调用与集成

以用户的目标入口和项目已有构建脚本为准。只有 kernel 时，可用与目标工具链匹配的直调入口补一个最小可验证调用。已有注册算子时，优先沿现有工程核对 Host 和 Device 模块、生成接口、测试及打包。直调有利于定位 kernel，注册或框架调用决定交付实际覆盖。

| 调用形态 | 重点核对 |
| --- | --- |
| Kernel 直调 | Host 传参顺序、指针和长度单位、设备内存、Tiling 布局、启动块数、workspace、stream 及同步。 |
| ACLNN 或工程化注册 | 算子原型、输入输出和属性、shape/dtype 推导、TilingKey 与编译变体、Host ABI。若接口分为 workspace 查询和执行，核对两阶段参数及 executor、workspace 与 stream 的生命周期。 |
| GE 或图调用 | 算子类型、注册产物与查找方式、推导与编译变体、动态 shape 以及图模式实际传递的格式与属性。 |
| PyTorch 等框架 | 检查 schema、dispatch 注册、框架与扩展 ABI、tensor 的 device/stride/format、当前 stream 以及需要的训练、图或动态行为。核对真实分派，捕获隐式转换或通用回退。 |

由构建日志、target 配置、实际编译器与头库确定构建输入。由调用日志、库解析和任务标识确定加载的产物，排查旧缓存、错插件目录、同名库与错设备变体。保留源码版本或文件摘要、产物标识及验证入口，便于同一工单回读。若接口声明、文档或安装内容冲突，记录对应版本和实际覆盖，最小编译探针只能确认被用到的声明及构建配置。

优先用通用终端和工程入口完成已授权的局部检查。有正式评测时沿用任务约定的运行入口，证据绑定到实际调用的实现。安装、部署或变更共享运行时沿用环境及执行授权。没有适用的设备时也可交付可构建源码、调用材料与编译证据，并说明集成验证到达的边界。

查接入时可从开发版指南定位，再使用匹配版本的接口说明、构建示例或实装 SDK。[Ascend C 运行时加载机制](https://asc.gitcode.com/guide/programming_guide/advanced_programming/aclnn_operator_development/invocation/runtime_loading_mechanism.html) · [Ascend C 图调用开发](https://asc.gitcode.com/guide/programming_guide/advanced_programming/operator_graph_development/operator_graph_development.html) · [Ascend op-plugin 扩展示例](https://github.com/Ascend/op-plugin/blob/master/examples/README.md)
