// Fixed-file, one-shot wrapper around the supplier's public C++ interface.
#include "TelegraphPole.h"
#include <cmath>
#include <iostream>
#include <stdexcept>
#include <string>

static float number(const char* text) {
    std::size_t used = 0;
    const std::string input(text);
    float value = std::stof(input, &used);
    if (used != input.size() || !std::isfinite(value) || value < 0)
        throw std::invalid_argument("invalid parameter");
    return value;
}

int main(int argc, char** argv) {
    try {
        if (argc != 1 && argc != 5) return 5;
        int mode = 0;
        float design = 0, exposed = 0, mark = 0;
        if (argc == 5) {
            if (std::string(argv[1]) != "0" && std::string(argv[1]) != "1") return 5;
            mode = argv[1][0] - '0';
            design = number(argv[2]); exposed = number(argv[3]); mark = number(argv[4]);
            if (exposed <= 0 || (mode == 0 && (design <= 0 || exposed > design))) return 5;
        }
        TelegraphPole sdk;
        if (!sdk.Authorize()) return 3;
        if (!sdk.OpenFile("1")) return 4;
        if (argc == 5) sdk.SetPoleInfo(mode, design, exposed, mark);
        std::string result;
        sdk.GetJsonResult(result);
        std::cout << "File opened successfully.\n----- Process completed -----\n" << result << '\n';
        return 0;
    } catch (const std::exception&) {
        return 5;
    } catch (...) {
        return 6;
    }
}
