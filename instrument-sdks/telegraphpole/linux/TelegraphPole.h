/**
 * @file        TelegraphPole.h
 * @brief       电杆数据分析 SDK 对外接口声明
 * @details     定义统一入口类 TelegraphPole，提供文件打开、参数设置、
 *              结果获取等导出接口；通过 TELEGRAPHPOLE_API 宏控制 DLL 的
 *              导出 / 导入。
 *
 * @author      wuzg
 * @version     1.0
 *
 * @copyright   Copyright (c) 2026 wuzg. All rights reserved.
 *
 * @history
 *      2026-09-07  wuzg  初版；新增 SetPoleInfo 模式切换接口。
 *      2026-09-14  wuzg  Linux端兼容修改
 */

#pragma once

#include <string>

#if defined(_WIN32)
  #ifdef TELEGRAPHPOLE_EXPORTS
    #define TELEGRAPHPOLE_API __declspec(dllexport)
  #else
    #define TELEGRAPHPOLE_API __declspec(dllimport)
  #endif
#else
  // Linux/macOS：配合 -fvisibility=hidden，仅导出本宏标记的符号
  #define TELEGRAPHPOLE_API __attribute__((visibility("default")))
#endif

/// 电杆数据分析 SDK 统一入口。
class TELEGRAPHPOLE_API TelegraphPole
{
public:
    TelegraphPole();
    ~TelegraphPole();

    /// <summary>
    /// 授权认证：校验 DLL 同目录下的 TelegraphPole.lic 授权文件。授权一次即可。
    /// </summary>
    /// <returns> true=授权成功；false=授权文件缺失/无效/过期 </returns>
    bool Authorize();

    /// <summary>
    /// 获取本机机器码（用于向厂商申请授权文件）
    /// </summary>
    /// <returns> 机器码字符串 </returns>
    std::string GetMachineCode();

    /// <summary>
    /// 打开电杆数据文件
    /// </summary>
    /// <param name="filename">  路径不带后缀，内部自动读取同名 .oac3 与 .bin        </param>
    /// <returns>                true：读取正常。  false：filename为空，或文件异常。 </returns>
    bool OpenFile(const std::string& filename);

    /// <summary>
    /// 获取分析后的结果 - Json 格式
    /// </summary>
    /// <param name="jsonResult"></param>
    void GetJsonResult(std::string& jsonResult);

    /// <summary>
    /// 获取分析后的结果 - Json 格式
    /// </summary>
    /// <param name="jsonResult">     输出：JSON 字符串                     </param>
    /// <param name="bOutputResults"> true=输出各测点逐条解析结果(Results)  </param>
    void GetJsonResult(std::string& jsonResult, bool bOutputResults);

    /// <summary>
    /// 获取指定条的分析波形数据
    /// </summary>
    /// <param name="data">  输出缓冲：按通道顺序拼接的采样点（长度 = 采样点数 × 通道数） </param>
    /// <param name="index"> 波形序号（0 ~ 波形总数-1）                            </param>
    /// <returns> true=成功；false=data 为空 / 未打开文件 / index 越界 </returns>
    bool GetData(float* data, int index);

    /// <summary>
    /// 修改|设置 电杆参数信息
    /// </summary>
    /// <param name="iElecPoleInfo"> 0=已知（使用 设计杆长/外露杆长/3m标记值）  1=未知（使用 外露杆长值|间距波速） </param>
    void SetPoleInfo(int iElecPoleInfo);

    /// <summary>
    /// 修改|设置 电杆参数信息
    /// </summary>
    /// <param name="iElecPoleInfo"> 0=已知（使用 设计杆长/外露杆长/3m标记值）  1=未知（使用 外露杆长值|间距波速） </param>
    /// <param name="fDesignL">      设计杆长               </param>
    /// <param name="fOutL">         外露杆长               </param>
    /// <param name="fMark3">        3m标记距地高度         </param>
    void SetPoleInfo(int iElecPoleInfo,float fDesignL,float fOutL,float fMark3);

    /// <summary>
    /// 是否同步检测缺陷信息 | 缺陷检测功能处理较为耗时：≈700ms/条/次
    /// </summary>
    /// <param name="bEnable"> 是否启用缺陷检测                     </param>
    /// <param name="bEnable"> 缺陷检测模式  0=精准 1=均衡 2=灵敏   </param>
    void SetEnableDetectDefects(bool bEnable,int iMode);

    /// <summary>
    /// 设定算法模式  0：新算法->2.25版本   1：上一版算法->2.24版本
    /// </summary>
    /// <param name="iAlgorithmMode"></param>
    void SetAlgorithm(int iAlgorithmMode);
};
