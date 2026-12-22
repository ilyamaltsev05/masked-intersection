cmake_minimum_required(VERSION 3.20)
project(MaskedIntersection LANGUAGES C CXX)

if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
    set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

set(MASKED_GRAPHBLAS_SOURCE_DIR "${CMAKE_CURRENT_SOURCE_DIR}/GraphBLAS"
    CACHE PATH "Local checkout of the GraphBLAS selector fork")
set(MASKED_LAGRAPH_SOURCE_DIR "${CMAKE_CURRENT_SOURCE_DIR}/LAGraph"
    CACHE PATH "Local checkout of LAGraph")

foreach(dependency IN ITEMS GRAPHBLAS LAGRAPH)
    if(NOT EXISTS "${MASKED_${dependency}_SOURCE_DIR}/CMakeLists.txt")
        message(FATAL_ERROR
            "${dependency} source not found at ${MASKED_${dependency}_SOURCE_DIR}. "
            "Run 'git submodule update --init --recursive' from the repository root, "
            "or set MASKED_${dependency}_SOURCE_DIR to a local checkout.")
    endif()
endforeach()

file(STRINGS "${MASKED_GRAPHBLAS_SOURCE_DIR}/Include/GraphBLAS.h" selector_api
    REGEX "^#define GrB_kronecker_sel\\(")
if(NOT selector_api)
    message(FATAL_ERROR
        "${MASKED_GRAPHBLAS_SOURCE_DIR} does not provide GrB_kronecker_sel; "
        "use the pinned GraphBLAS selector fork.")
endif()

# These dependency revisions generate headers and JIT sources in their source
# trees. Stage them under the build directory to keep the checkouts untouched.
set(dependency_sources "${CMAKE_CURRENT_BINARY_DIR}/dependency-src")
if(NOT EXISTS "${dependency_sources}/GraphBLAS/CMakeLists.txt")
    file(COPY "${MASKED_GRAPHBLAS_SOURCE_DIR}/" DESTINATION "${dependency_sources}/GraphBLAS"
        PATTERN ".git" EXCLUDE)
endif()
if(NOT EXISTS "${dependency_sources}/LAGraph/CMakeLists.txt")
    file(COPY "${MASKED_LAGRAPH_SOURCE_DIR}/" DESTINATION "${dependency_sources}/LAGraph"
        PATTERN ".git" EXCLUDE)
endif()

function(add_benchmark_dependencies)
    set(BUILD_SHARED_LIBS OFF)
    set(BUILD_STATIC_LIBS ON)
    set(BUILD_TESTING OFF)
    set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "")
    set(SUITESPARSE_USE_CUDA OFF)
    set(SUITESPARSE_USE_FORTRAN OFF)

    # Do not populate GraphBLAS's default per-user, per-version JIT cache.
    set(saved_jit_cache "$ENV{GRAPHBLAS_CACHE_PATH}")
    set(ENV{GRAPHBLAS_CACHE_PATH} "${jit_cache}")
    add_subdirectory("${dependency_sources}/GraphBLAS" dependency-build/GraphBLAS EXCLUDE_FROM_ALL)
    if(saved_jit_cache STREQUAL "")
        unset(ENV{GRAPHBLAS_CACHE_PATH})
    else()
        set(ENV{GRAPHBLAS_CACHE_PATH} "${saved_jit_cache}")
    endif()

    # This built-in LAGraph integration uses the targets above instead of
    # FindGraphBLAS, which would otherwise look for installed libraries.
    set(SUITESPARSE_ROOT_CMAKELISTS ON)
    add_subdirectory("${dependency_sources}/LAGraph" dependency-build/LAGraph EXCLUDE_FROM_ALL)
endfunction()

set(jit_cache "${CMAKE_CURRENT_BINARY_DIR}/graphblas-jit")
add_benchmark_dependencies()

set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}/build"
    CACHE PATH "Directory for the benchmark executables")
# Keep the public paths stable even with a multi-configuration generator.
set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "$<1:${CMAKE_RUNTIME_OUTPUT_DIRECTORY}>")
add_executable(masked src/masked_states.c)
add_executable(tensor src/straightforward.c)
foreach(target IN ITEMS masked tensor)
    target_compile_features(${target} PRIVATE c_std_11)
    target_compile_options(${target} PRIVATE -O3 -march=native -Wall -Wextra -Werror)
    target_compile_definitions(${target} PRIVATE
        _POSIX_C_SOURCE=200809L BENCHMARK_GRAPHBLAS_CACHE_PATH="${jit_cache}")
    target_link_libraries(${target} PRIVATE LAGraph_static)
endforeach()

add_executable(yago2s-full-mm scripts/yago2s_full_mm.cpp)
target_compile_features(yago2s-full-mm PRIVATE cxx_std_17)
