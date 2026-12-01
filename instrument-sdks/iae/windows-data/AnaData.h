#pragma once
/// <summary>
/// 分析数据类 AnaData（对外发布类）。
///
/// 发布方式：
///   本类通过 IAE_ANA_API 导出，三方包含 AnaData.h，并链接
///   IAE_Ana.dll（Windows）或 libIAE_Ana.so（Linux）。
///
/// 目前对外公开的接口只有 AnaFile()，后续函数请在下方“开发函数区”中自行添加。
/// 注意：C++ 类导出要求三方使用兼容的编译器和 C++ 运行库。
/// </summary>
#include <string>
#include "IAEAnaExport.h"

namespace IAEAna
{

class IAE_ANA_API AnaData
{
public:
    AnaData() noexcept;
    ~AnaData();

    /// <summary>
    /// 授权认证：校验 DLL 同目录下的 IAE.lic 授权文件。授权一次即可。
    /// </summary>
    /// <returns> true=授权成功；false=授权文件缺失/无效/过期 </returns>
    bool Authorize();

    /// <summary>
    /// 获取本机机器码（用于向厂商申请授权文件）
    /// </summary>
    /// <returns> 机器码字符串 </returns>
    std::string GetMachineCode();

    /// <summary>
    /// 设置频谱分析参数 · 已有默认值，可不设定
    /// </summary>
    /// <param name="_iSpecAnaType">    频谱分析类型：(0:FFT,1:FFTms)FFT或者(2:MEM)               </param>
    /// <param name="_iDspSpec">        纵坐标模式  0：标准    1：对数增强   2：幂函数增强        </param>
    /// <param name="_iFFTType">        FFT表示内容 0：振幅频谱    1：功率频谱                    </param>
    /// <param name="_iMEMMode">        MEM解析设定 0：自动最优化  1：增加稳定性  2：增加分辨力   </param>
    /// <param name="_iMODPULSE">       冲击修正                                                  </param>
    /// <param name="_iNORML">          振幅归一化                                                </param>
    /// <param name="_iSMOOTHFFT">      FFT平滑                                                   </param>
    /// <param name="_iMODSENRESN">     自动修正                                                  </param>
    /// <param name="_fSENDOMFRQ">      固有频率                                                  </param>
    /// <param name="_fSENDAMPRATIO">   阻尼比                                                    </param>
    /// <param name="_fTmax">           计算最长时间(ms) MEM                                      </param>
    /// <param name="_fTmin">           计算最短时间(ms) MEM                                      </param>
    /// <param name="_fTint">           计算时间间隔(ms) MEM                                      </param>
    /// <param name="_fxStart">         FFT频谱数据显示的开始位置在所有频谱数据的开始频率         </param>
    /// <param name="_fxFinal">         FFT频谱数据显示的结束位置在所有频谱数据的截止频率         </param>
    void SetSpecParams(int _iSpecAnaType, int _iDspSpec, int _iFFTType, int _iMEMMode,
        int _iMODPULSE, int _iNORML, int _iSMOOTHFFT,
        int _iMODSENRESN, float _fSENDOMFRQ, float _fSENDAMPRATIO,
        float _fTmax, float _fTmin, float _fTint, float _fxStart, float _fxFinal);

    /// <summary>
    /// 设置波形解析参数 · 已有默认值，可不设定
    /// </summary>
    /// <param name="_IsVoltBaseMod">       基准线补正                                </param>
    /// <param name="_iNoiseTreatType">     波形处理方式 0:none  1:bpf  2:emd  3:denosing-小波  4:leastsquare-最小二乘  5:hanming-汉明</param>
    /// <param name="_iAvgSmoTimes">        移动平滑的次数                            </param>
    /// <param name="_iIntergrationType">   积分处理  0：加速度   1：速度    2：位移  </param>
    /// <param name="_fFacTrigNoise">       频道间混信消除 值  >=1时为自动            </param>
    /// <param name="_fupl">                带通滤波器的上限 Khz                      </param>
    /// <param name="_flol">                带通滤波器的下限 Khz                      </param>
    /// <param name="_fSmoth">              BPF的过渡频率 Khz                         </param>
    /// <param name="_iNumimf">             【设置EMD_IMF】分组框中【消除阶数】       </param>
    /// <param name="_imaa">                【设置EMD_IMF】分组框中【跳跃点数】       </param>
    void SetWaveAnaParams(bool _IsVoltBaseMod, int _iNoiseTreatType, int _iAvgSmoTimes, int _iIntergrationType,
        float _fFacTrigNoise, float _fupl, float _flol, float _fSmoth, int _iNumimf, int _imaa);

    /// <summary>
    /// 逐参数设置 IAE 评估参数到 compiaeewrieev
    /// </summary>
    /// <param name="_fYmin">           Y开始位置                       </param>
    /// <param name="_fDy">             Y测点间隔                       </param>
    /// <param name="_iYNum">           Y测点敲击次数-未使用默认1       </param>
    /// <param name="_sDetDirec">       检测方向：水平、垂直            </param>
    /// <param name="_fIEVp">           弹性波速                        </param>
    /// <param name="_bModVpStr">       波速自动修正                    </param>
    /// <param name="_fDesignThick1">   </param>
    /// <param name="_fDesignThick2">   </param>
    /// <param name="_fDesignThick3">   </param>
    /// <param name="_fDesignThick4">   </param>
    /// <param name="_fDesignThick5">   </param>
    /// <param name="_fDesignThick6">   </param>
    /// <param name="_fDesignThick7">   </param>
    /// <param name="_fDesignThick8">   </param>
    /// <param name="_fDisPoint1">      </param>
    /// <param name="_fDisPoint2">      </param>
    /// <param name="_fDisPoint3">      </param>
    /// <param name="_fDisPoint4">      </param>
    /// <param name="_fDisPoint5">      </param>
    /// <param name="_fDisPoint6">      </param>
    /// <param name="_fDisPoint7">      </param>
    /// <param name="_fDisPoint8">      </param>
    void SetCompIaeewrieevParams(
        float       _fYmin,
        float       _fDy,
        int         _iYNum,
        std::string _sDetDirec,
        float       _fIEVp,
        bool        _bModVpStr,
        // 厚度 1~8
        float       _fDesignThick1,
        float       _fDesignThick2,
        float       _fDesignThick3,
        float       _fDesignThick4,
        float       _fDesignThick5,
        float       _fDesignThick6,
        float       _fDesignThick7,
        float       _fDesignThick8,
        // 测点距离 1~8
        float       _fDisPoint1,
        float       _fDisPoint2,
        float       _fDisPoint3,
        float       _fDisPoint4,
        float       _fDisPoint5,
        float       _fDisPoint6,
        float       _fDisPoint7,
        float       _fDisPoint8);

    /**
    * @brief 从 compiaeewrieev 逐字段获取参数（用于展示/回传）
    *        通过引用输出参数返回各值
    */
    void GetCompIaeewrieevParams(
        float& _fYmin,
        float& _fDy,
        int& _iYNum,
        std::string& _sDetDirec,
        float& _fIEVp,
        bool& _bModVpStr,
        // 厚度 1~8
        float& _fDesignThick1,
        float& _fDesignThick2,
        float& _fDesignThick3,
        float& _fDesignThick4,
        float& _fDesignThick5,
        float& _fDesignThick6,
        float& _fDesignThick7,
        float& _fDesignThick8,
        // 测点距离 1~8
        float& _fDisPoint1,
        float& _fDisPoint2,
        float& _fDisPoint3,
        float& _fDisPoint4,
        float& _fDisPoint5,
        float& _fDisPoint6,
        float& _fDisPoint7,
        float& _fDisPoint8);

    /// <summary>
    /// 设置输出图像尺寸，默认 500*500
    /// </summary>
    /// <param name="outWidth">  宽  </param>
    /// <param name="outHeight"> 高  </param>
    void SetBmpSize(int outWidth, int outHeight);

    /// <summary>
    /// 读取并分析声频数据文件（*.bin&*.oac3） -> 保存图像结果（*.bmp）。
    /// 文件名以 UTF-8 输入防止异常
    /// </summary>
    /// <param name="filename">     打开文件名：路径不带扩展名，内部读取同名 .oac3 与 .bin               </param>
    /// <param name="savename">     保存文件名：路径不带扩展名，自动补齐：.bmp 【推荐设置与打开名一致】  </param>
    /// <returns>  0=成功；其他非 0 值错误码 </returns>
    int AnaFile(const std::string& filename, const std::string& savename);

    /// <summary>
    /// 获取分析结果图像实际坐标范围
    /// </summary>
    /// <param name="fxmin">    x坐标 min     </param>
    /// <param name="fxmax">    x坐标 max     </param>
    /// <param name="fymin">    y坐标 min     </param>
    /// <param name="fymax">    y坐标 max     </param>
    void GetAxis(float& fxmin, float& fxmax, float& fymin, float& fymax);
};

} // namespace IAEAna
