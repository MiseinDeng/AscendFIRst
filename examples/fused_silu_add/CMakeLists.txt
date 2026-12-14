cmake_minimum_required(VERSION 3.16)
find_package(ASC REQUIRED)
project(af_fused_silu_add LANGUAGES ASC CXX)

if(NOT NPU_ARCH OR NOT ASCEND_HOME_PATH)
    message(FATAL_ERROR "Provide the target NPU_ARCH and the installed ASCEND_HOME_PATH")
endif()

add_library(af_fused_silu_add SHARED launch.asc)
target_compile_options(af_fused_silu_add PRIVATE $<$<COMPILE_LANGUAGE:ASC>:--npu-arch=${NPU_ARCH}>)
target_include_directories(af_fused_silu_add PRIVATE
    "${ASCEND_HOME_PATH}/include"
    "${ASCEND_HOME_PATH}/${CMAKE_SYSTEM_PROCESSOR}-linux/include")
target_link_directories(af_fused_silu_add PRIVATE
    "${ASCEND_HOME_PATH}/lib64"
    "${ASCEND_HOME_PATH}/${CMAKE_SYSTEM_PROCESSOR}-linux/lib64")
target_link_libraries(af_fused_silu_add PRIVATE ascendcl ascendc_runtime)
set_target_properties(af_fused_silu_add PROPERTIES LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}")
