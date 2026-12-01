#pragma once
/// <summary>
/// IAE_Ana 库的跨平台导出宏。
/// Windows：__declspec(dllexport / dllimport)
/// Linux  ：__attribute__((visibility("default")))
///
/// 构建动态库时定义 IAE_ANA_EXPORTS；构建/使用静态库时定义 IAE_ANA_STATIC。
/// </summary>

#define IAE_ANA_VERSION_MAJOR 1
#define IAE_ANA_VERSION_MINOR 0
#define IAE_ANA_VERSION_PATCH 0
#define IAE_ANA_VERSION_STRING "1.0.0"

#if defined(_WIN32) || defined(__CYGWIN__)
#  if defined(IAE_ANA_STATIC)
#    define IAE_ANA_API
#  elif defined(IAE_ANA_EXPORTS) || defined(IAE_Ana_EXPORTS)
#    define IAE_ANA_API __declspec(dllexport)
#  else
#    define IAE_ANA_API __declspec(dllimport)
#  endif
#  define IAE_ANA_CALL __cdecl
#else
#  if defined(__GNUC__) || defined(__clang__)
#    define IAE_ANA_API __attribute__((visibility("default")))
#  else
#    define IAE_ANA_API
#  endif
#  define IAE_ANA_CALL
#endif
