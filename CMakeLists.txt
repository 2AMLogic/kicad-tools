# Root CMakeLists.txt for building C++ native extensions
# Driven by `kct build-native` and `scripts/build-cpp.sh`, which both run
# cmake on this file. The Python package is built by hatchling and never
# compiles these extensions: the `native` extra supplies the build tooling
# (nanobind, cmake, ninja), not a built backend.
#
# Usage:
#   uv run kct build-native   # Build and install all three extensions
#   ./scripts/build-cpp.sh    # Build all three, install the router extension
#
# Manual build (for development):
#   cmake -B build -S . -DCMAKE_BUILD_TYPE=Release
#   cmake --build build
#   cp build/router_cpp.*.so src/kicad_tools/router/
#   cp build/placement_cpp.*.so src/kicad_tools/placement/
#   cp build/drc_cpp.*.so src/kicad_tools/drc/

cmake_minimum_required(VERSION 3.15...3.27)
project(kicad_tools_native LANGUAGES CXX)

# Include the router C++ module
add_subdirectory(src/kicad_tools/router/cpp)

# Include the placement C++ module
add_subdirectory(src/kicad_tools/placement/cpp)

# Include the DRC C++ module (pad-to-pad clearance checking, issue #1719).
# Sat unbuilt for the whole project history: this directory was never added
# as a subdirectory of the root project, so `kct build-native` never
# compiled or installed it and the DRC clearance hot loop always ran the
# pure-Python fallback -- see issue #5240.
add_subdirectory(src/kicad_tools/drc/cpp)
