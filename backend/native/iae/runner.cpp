#include "AnaData.h"

#include <charconv>
#include <cmath>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <locale>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

namespace {

namespace fs = std::filesystem;

constexpr int kMaxImageDimension = 4096;

enum ExitCode {
    invalid_request = 2,
    license_failure = 3,
    analysis_failure = 4,
    missing_image = 5,
    runner_failure = 6,
};

struct SpectrumParameters {
    int analysis_type;
    int display_mode;
    int fft_type;
    int mem_mode;
    int pulse_correction;
    int amplitude_normalization;
    int fft_smoothing;
    int sensor_correction;
    float sensor_frequency;
    float sensor_damping;
    float maximum_time;
    float minimum_time;
    float time_interval;
    float start_frequency;
    float final_frequency;

    void set(IAEAna::AnaData& analysis) const {
        analysis.SetSpecParams(
            analysis_type, display_mode, fft_type, mem_mode, pulse_correction,
            amplitude_normalization, fft_smoothing, sensor_correction, sensor_frequency,
            sensor_damping, maximum_time, minimum_time, time_interval, start_frequency,
            final_frequency);
    }
};

struct WaveformParameters {
    bool baseline_correction;
    int noise_treatment;
    int smoothing_passes;
    int integration_type;
    float trigger_noise;
    float bandpass_upper;
    float bandpass_lower;
    float bandpass_transition;
    int emd_order;
    int emd_skip_points;

    void set(IAEAna::AnaData& analysis) const {
        analysis.SetWaveAnaParams(
            baseline_correction, noise_treatment, smoothing_passes, integration_type,
            trigger_noise, bandpass_upper, bandpass_lower, bandpass_transition,
            emd_order, emd_skip_points);
    }
};

class Arguments {
public:
    explicit Arguments(const std::vector<std::string>& args) : args_(args) {}

    bool done() const {
        return position_ == args_.size();
    }

    const std::string& next() {
        if (done() || args_[position_].empty()) {
            throw std::invalid_argument("Missing argument.");
        }
        return args_[position_++];
    }

    int integer() {
        const std::string& value = next();
        int result = 0;
        const char* end = value.data() + value.size();
        const auto parsed = std::from_chars(value.data(), end, result);
        if (parsed.ec != std::errc{} || parsed.ptr != end) {
            throw std::invalid_argument("Expected an integer.");
        }
        return result;
    }

    int integer_in_range(int minimum, int maximum) {
        const int value = integer();
        if (value < minimum || value > maximum) {
            throw std::invalid_argument("Integer option is outside its supported range.");
        }
        return value;
    }

    float number() {
        std::istringstream input(next());
        input.imbue(std::locale::classic());
        float result = 0;
        if (!(input >> result) || input.peek() != std::char_traits<char>::eof() ||
            !std::isfinite(result)) {
            throw std::invalid_argument("Expected a finite number.");
        }
        return result;
    }

private:
    const std::vector<std::string>& args_;
    size_t position_ = 0;
};

struct AnalysisRequest {
    fs::path input_stem;
    fs::path output_stem;
    int width = 0;
    int height = 0;
    bool result_data = false;
    std::optional<SpectrumParameters> spectrum;
    std::optional<WaveformParameters> waveform;
};

AnalysisRequest read_request(const std::vector<std::string>& args) {
    Arguments arguments(args);
    AnalysisRequest request;
    while (!arguments.done()) {
        const std::string_view option = arguments.next();
        if (option == "--input-stem" && request.input_stem.empty()) {
            request.input_stem = fs::u8path(arguments.next());
        } else if (option == "--output-stem" && request.output_stem.empty()) {
            request.output_stem = fs::u8path(arguments.next());
        } else if (option == "--width" && request.width == 0) {
            request.width = arguments.integer_in_range(1, kMaxImageDimension);
        } else if (option == "--height" && request.height == 0) {
            request.height = arguments.integer_in_range(1, kMaxImageDimension);
#ifdef IAE_RESULT_DATA
        } else if (option == "--result-data" && !request.result_data) {
            request.result_data = true;
#endif
        } else if (option == "--spectrum" && !request.spectrum) {
            request.spectrum = SpectrumParameters{
                arguments.integer_in_range(0, 2),
                arguments.integer_in_range(0, 2),
                arguments.integer_in_range(0, 1),
                arguments.integer_in_range(0, 2),
                arguments.integer_in_range(0, 1),
                arguments.integer_in_range(0, 1),
                arguments.integer_in_range(0, 1),
                arguments.integer_in_range(0, 1),
                arguments.number(), arguments.number(), arguments.number(), arguments.number(),
                arguments.number(), arguments.number(), arguments.number(),
            };
        } else if (option == "--waveform" && !request.waveform) {
            request.waveform = WaveformParameters{
                arguments.integer_in_range(0, 1) == 1,
                arguments.integer_in_range(0, 5),
                arguments.integer(),
                arguments.integer_in_range(0, 2),
                arguments.number(), arguments.number(), arguments.number(), arguments.number(),
                arguments.integer(), arguments.integer(),
            };
        } else {
            throw std::invalid_argument("Unknown or repeated option.");
        }
    }

    if (!request.input_stem.is_absolute() || !request.input_stem.has_filename() ||
        !request.output_stem.is_absolute() || !request.output_stem.has_filename()) {
        throw std::invalid_argument("Absolute input and output stems are required.");
    }
    if ((request.width == 0) != (request.height == 0)) {
        throw std::invalid_argument("Width and height must be specified together.");
    }
    return request;
}

fs::path with_suffix(fs::path path, std::string_view suffix) {
    path += fs::u8path(suffix);
    return path;
}

#ifdef IAE_RESULT_DATA
void write_result_data(IAEAna::AnaData& analysis, const fs::path& path) {
    float x_start{}, x_end{}, y_start{}, y_end{}, mileage{}, interval{}, speed{};
    int impacts{};
    std::string direction;
    bool correct_speed{};
    float thickness[8]{}, distances[8]{};
    analysis.GetAxis(x_start, x_end, y_start, y_end);
    analysis.GetCompIaeewrieevParams(
        mileage, interval, impacts, direction, speed, correct_speed,
        thickness[0], thickness[1], thickness[2], thickness[3],
        thickness[4], thickness[5], thickness[6], thickness[7],
        distances[0], distances[1], distances[2], distances[3],
        distances[4], distances[5], distances[6], distances[7]);

    if (direction.size() > 128) {
        throw std::runtime_error("Invalid SDK direction.");
    }
    std::ofstream output;
    output.exceptions(std::ios::failbit | std::ios::badbit);
    output.open(path, std::ios::binary);
    output.imbue(std::locale::classic());
    output << std::setprecision(std::numeric_limits<float>::max_digits10)
        << "{\"coordinates\":{\"x_start\":" << x_start << ",\"x_end\":" << x_end
        << ",\"y_start\":" << y_start << ",\"y_end\":" << y_end
        << "},\"mileage_start_m\":" << mileage << ",\"point_interval_m\":" << interval
        << ",\"impacts_per_point\":" << impacts << ",\"wave_speed_km_s\":" << speed
        << ",\"auto_wave_speed_correction\":" << std::boolalpha << correct_speed
        << ",\"direction_utf8_hex\":\"";
    // Preserve the SDK string bytes without placing unescaped text into JSON.
    constexpr char hex[] = "0123456789abcdef";
    for (unsigned char byte : direction) {
        output << hex[byte >> 4] << hex[byte & 15];
    }
    output << "\",\"design_thickness_m\":[";
    for (int index = 0; index < 8; ++index) {
        output << (index ? "," : "") << thickness[index];
    }
    output << "],\"point_distances_m\":[";
    for (int index = 0; index < 8; ++index) {
        output << (index ? "," : "") << distances[index];
    }
    output << "]}\n";
    output.close();
}
#endif

int run(const std::vector<std::string>& args) {
#ifdef IAE_RESULT_DATA
    if (args.size() == 1 && args.front() == "--machine-code") {
        IAEAna::AnaData analysis;
        const std::string machine_code = analysis.GetMachineCode();
        if (machine_code.empty()) {
            std::cerr << "IAE SDK returned an empty machine code.\n";
            return runner_failure;
        }
        std::cout << machine_code << "\n";
        return 0;
    }
#endif
    if (args.size() == 1 && args.front() == "--check-license") {
        IAEAna::AnaData analysis;
        if (!analysis.Authorize()) {
            std::cerr << "IAE license is missing or invalid.\n";
            return license_failure;
        }
        return 0;
    }

    const AnalysisRequest request = read_request(args);
    const fs::path bitmap = with_suffix(request.output_stem, ".bmp");
    if (!fs::is_regular_file(with_suffix(request.input_stem, ".bin")) ||
        !fs::is_regular_file(with_suffix(request.input_stem, ".oac3"))) {
        throw std::invalid_argument("The input stem must identify a BIN and OAC3 pair.");
    }
    if (!fs::is_directory(bitmap.parent_path()) || fs::exists(bitmap) || fs::is_symlink(bitmap)) {
        throw std::invalid_argument("A new BMP path in an existing directory is required.");
    }
#ifdef IAE_RESULT_DATA
    const fs::path result_data = with_suffix(request.output_stem, ".iae.json");
    if (request.result_data && (fs::exists(result_data) || fs::is_symlink(result_data))) {
        throw std::invalid_argument("A new IAE result data path is required.");
    }
#endif

    IAEAna::AnaData analysis;
    if (!analysis.Authorize()) {
        std::cerr << "IAE license is missing or invalid.\n";
        return license_failure;
    }
    if (request.waveform) {
        request.waveform->set(analysis);
    }
    if (request.spectrum) {
        request.spectrum->set(analysis);
    }
    if (request.width != 0) {
        analysis.SetBmpSize(request.width, request.height);
    }
    const int vendor_status = analysis.AnaFile(
        request.input_stem.u8string(), request.output_stem.u8string());
    if (vendor_status != 0) {
        std::cerr << "IAE analysis failed with vendor code " << vendor_status << ".\n";
        return analysis_failure;
    }
    if (!fs::is_regular_file(bitmap) || fs::is_symlink(bitmap) || fs::file_size(bitmap) == 0) {
        std::cerr << "IAE did not produce a BMP image.\n";
        return missing_image;
    }
#ifdef IAE_RESULT_DATA
    if (request.result_data) {
        write_result_data(analysis, result_data);
    }
#endif
    return 0;
}

}  // namespace

#ifdef _WIN32
int wmain(int argc, wchar_t** argv) {
#else
int main(int argc, char** argv) {
#endif
    try {
        std::vector<std::string> arguments;
        for (int index = 1; index < argc; ++index) {
#ifdef _WIN32
            arguments.push_back(fs::path(argv[index]).u8string());
#else
            arguments.emplace_back(argv[index]);
#endif
        }
        return run(arguments);
    } catch (const std::invalid_argument& error) {
        std::cerr << error.what() << "\n";
        return invalid_request;
    } catch (const std::exception&) {
        std::cerr << "IAE runner could not complete the request.\n";
        return runner_failure;
    } catch (...) {
        std::cerr << "IAE runner encountered an unexpected SDK failure.\n";
        return runner_failure;
    }
}
