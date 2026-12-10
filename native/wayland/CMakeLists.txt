cmake_minimum_required(VERSION 3.20)
project(pyaudiohost_wayland VERSION 1.0 LANGUAGES C CXX)

if(NOT CMAKE_SYSTEM_NAME STREQUAL "Linux")
    message(FATAL_ERROR "The Wayland editor component requires Linux")
endif()

include(FetchContent)
include(GNUInstallDirs)
find_package(Threads REQUIRED)
find_package(Git REQUIRED)
find_package(PkgConfig REQUIRED)
pkg_check_modules(WL REQUIRED wayland-client>=1.22 wayland-server>=1.22 wayland-protocols>=1.34)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
# The delegate uses its directory name as an include prefix.
set(delegate_patch "${CMAKE_CURRENT_SOURCE_DIR}/delegate-lifetime.patch")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${delegate_patch}")
file(SHA256 "${delegate_patch}" patch_hash)
set(delegate_name "wayland_delegate_${patch_hash}")
FetchContent_Declare(${delegate_name}
    GIT_REPOSITORY https://github.com/cclsoftware/wayland-server-delegate.git
    GIT_TAG 86c32c61f0c861448635c041da5c343ce097ccff
    SOURCE_DIR "${CMAKE_CURRENT_BINARY_DIR}/vendor/${patch_hash}/wayland-server-delegate"
    PATCH_COMMAND "${CMAKE_COMMAND}" "-DGIT=${GIT_EXECUTABLE}" "-DPATCH=${delegate_patch}"
                  -P "${CMAKE_CURRENT_SOURCE_DIR}/apply-patch.cmake")
if(FETCHCONTENT_SOURCE_DIR_WAYLAND_DELEGATE)
    # FetchContent skips PATCH_COMMAND for local overrides. Keep the supplied source
    # pristine and preserve the directory name used by delegate header includes.
    get_filename_component(local_source "${FETCHCONTENT_SOURCE_DIR_WAYLAND_DELEGATE}" REALPATH)
    if(NOT EXISTS "${local_source}/cmake/wayland-server-delegate-config.cmake")
        message(FATAL_ERROR "Invalid local Wayland delegate source directory: ${local_source}")
    endif()
    set(stage_root "${CMAKE_CURRENT_BINARY_DIR}/local-wayland-delegates")
    file(RELATIVE_PATH stage_relative "${local_source}" "${stage_root}")
    if(NOT IS_ABSOLUTE "${stage_relative}" AND NOT "${stage_relative}" MATCHES "^\\.\\.(/|$)")
        message(FATAL_ERROR "The build directory must be outside the supplied delegate source")
    endif()
    file(GLOB entries CONFIGURE_DEPENDS "${local_source}/*")
    list(REMOVE_ITEM entries "${local_source}/.git")
    set(inputs "")
    foreach(entry IN LISTS entries)
        if(IS_DIRECTORY "${entry}")
            file(GLOB_RECURSE children LIST_DIRECTORIES FALSE CONFIGURE_DEPENDS "${entry}/*")
            list(APPEND inputs ${children})
        else()
            list(APPEND inputs "${entry}")
        endif()
    endforeach()
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${inputs})
    set(manifest "${patch_hash}")
    foreach(input IN LISTS inputs)
        file(RELATIVE_PATH relative "${local_source}" "${input}")
        file(SHA256 "${input}" digest)
        string(APPEND manifest "\n${relative} ${digest}")
    endforeach()
    string(SHA256 tree_hash "${manifest}")
    set(published "${stage_root}/${tree_hash}")
    set(wayland_delegate_SOURCE_DIR "${published}/wayland-server-delegate")
    if(NOT IS_DIRECTORY "${wayland_delegate_SOURCE_DIR}")
        string(RANDOM nonce)
        set(pending "${stage_root}/pending-${nonce}")
        set(candidate "${pending}/wayland-server-delegate")
        file(COPY "${local_source}/" DESTINATION "${candidate}" PATTERN ".git" EXCLUDE)
        execute_process(
            COMMAND "${CMAKE_COMMAND}" -E env --unset=GIT_DIR --unset=GIT_WORK_TREE
                    "GIT_CEILING_DIRECTORIES=${stage_root}" "${CMAKE_COMMAND}"
                    "-DGIT=${GIT_EXECUTABLE}" "-DPATCH=${delegate_patch}"
                    -P "${CMAKE_CURRENT_SOURCE_DIR}/apply-patch.cmake"
            WORKING_DIRECTORY "${candidate}" COMMAND_ERROR_IS_FATAL ANY)
        file(RENAME "${pending}" "${published}")
    endif()
else()
    FetchContent_MakeAvailable(${delegate_name})
    FetchContent_GetProperties(${delegate_name} SOURCE_DIR wayland_delegate_SOURCE_DIR)
endif()
# Override the path cached by the upstream config when the patch changes.
set(serverdelegate_dir "${wayland_delegate_SOURCE_DIR}")
set(WAYLAND_PROTOCOLS "unstable/xdg-decoration/xdg-decoration-unstable-v1.xml")
include("${wayland_delegate_SOURCE_DIR}/cmake/wayland-server-delegate-config.cmake")

add_library(pyaudiohost-wayland SHARED runtime.cpp sdk/clientcontext.cpp sdk/surfacedelegate.cpp)
target_include_directories(pyaudiohost-wayland PRIVATE sdk)
target_link_libraries(pyaudiohost-wayland PRIVATE wayland-server-delegate Threads::Threads)
target_link_options(pyaudiohost-wayland PRIVATE
    "LINKER:--no-undefined" "LINKER:--version-script=${CMAKE_CURRENT_SOURCE_DIR}/exports.map")
set_target_properties(pyaudiohost-wayland PROPERTIES SOVERSION 1)
install(TARGETS pyaudiohost-wayland LIBRARY DESTINATION "${CMAKE_INSTALL_LIBDIR}")
install(FILES sdk/LICENSE.txt DESTINATION "${CMAKE_INSTALL_DATADIR}/licenses/pyaudiohost-wayland"
        RENAME Steinberg-MIT.txt)
install(FILES "${wayland_delegate_SOURCE_DIR}/license.txt"
        DESTINATION "${CMAKE_INSTALL_DATADIR}/licenses/pyaudiohost-wayland"
        RENAME Wayland-Server-Delegate.txt)

option(PYAUDIOHOST_WAYLAND_TESTS "Build compositor interoperability test" OFF)
if(PYAUDIOHOST_WAYLAND_TESTS)
    enable_testing()
    add_executable(wayland-editor-test tests/editor.cpp)
    target_link_libraries(wayland-editor-test PRIVATE pyaudiohost-wayland wayland-client wayland_protocols)
    add_test(NAME wayland-editor COMMAND wayland-editor-test)
    add_test(NAME wayland-inherited COMMAND wayland-editor-test --inherited)
    add_executable(wayland-output-test tests/outputs.cpp)
    target_link_libraries(wayland-output-test PRIVATE wayland-server-delegate)
    add_test(NAME wayland-output-hotplug COMMAND wayland-output-test)
    set_tests_properties(wayland-editor wayland-inherited wayland-output-hotplug PROPERTIES TIMEOUT 30)
endif()
