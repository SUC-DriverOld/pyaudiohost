// A plug-in-side Wayland client. Execute under a compositor with DISPLAY unset.
#include "input.hpp"
#include "xdg-shell-client-protocol.h"
#include <wayland-client.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <string>
#include <unistd.h>
#include <cstdlib>
#include <cstdio>
#include <cstring>

extern "C" {
void* pah_wl_create(const char*, int, int);
int pah_wl_poll(void*, int*, int*);
void pah_wl_resize(void*, int, int);
void pah_wl_destroy(void*);
wl_display* pah_wl_connect();
int pah_wl_disconnect(wl_display*);
void* pah_wl_proxy(void*, wl_display*, int);
}

static void require(bool value, const char* message) {
    if (!value) {
        std::fprintf(stderr, "%s\n", message);
        std::exit(1);
    }
}

struct Globals {
    wl_compositor* compositor{};
    wl_subcompositor* subs{};
    wl_shm* shm{};
    xdg_wm_base* shell{};
    Input* input{};
    bool argb = false, xrgb = false;
};

static void bind(void* data, wl_registry* registry, uint32_t id, const char* name, uint32_t version) {
    auto& g = *static_cast<Globals*>(data);
    if (g.input && !std::strcmp(name, "wl_seat")) g.input->bind(registry, id, 1);
    if (!std::strcmp(name, "xdg_wm_base"))
        g.shell = static_cast<xdg_wm_base*>(wl_registry_bind(registry, id, &xdg_wm_base_interface, 1));
    if (!std::strcmp(name, "wl_compositor"))
        g.compositor = static_cast<wl_compositor*>(wl_registry_bind(registry, id, &wl_compositor_interface, g.input && version >= 4 ? 4 : 1));
    if (!std::strcmp(name, "wl_subcompositor"))
        g.subs = static_cast<wl_subcompositor*>(wl_registry_bind(registry, id, &wl_subcompositor_interface, 1));
    if (!std::strcmp(name, "wl_shm")) {
        static const wl_shm_listener listener{[](void* data, wl_shm*, uint32_t format) {
            auto& state = *static_cast<Globals*>(data);
            state.argb |= format == WL_SHM_FORMAT_ARGB8888;
            state.xrgb |= format == WL_SHM_FORMAT_XRGB8888;
        }};
        g.shm = static_cast<wl_shm*>(wl_registry_bind(registry, id, &wl_shm_interface, 1));
        wl_shm_add_listener(g.shm, &listener, &g);
    }
}

static void render(void* window, wl_display* display, wl_display* observer = nullptr) {
    Input input;
    Globals g;
    if (observer) g.input = &input;
    auto* registry = wl_display_get_registry(display);
    const wl_registry_listener globals{bind, [](void*, wl_registry*, uint32_t) {}};
    wl_registry_add_listener(registry, &globals, &g);
    require(wl_display_roundtrip(display) >= 0 && g.compositor && g.subs && g.shm && g.shell, "nested registry");
    require(wl_display_roundtrip(display) >= 0 && g.argb && g.xrgb, "nested SHM formats");
    auto* positioner = xdg_wm_base_create_positioner(g.shell);
    xdg_positioner_set_size(positioner, 32, 32);
    xdg_positioner_destroy(positioner);
    xdg_wm_base_destroy(g.shell);
    auto* parent = static_cast<wl_surface*>(pah_wl_proxy(window, display, 0));
    require(parent && parent == pah_wl_proxy(window, display, 0), "parent identity");
    require(pah_wl_proxy(window, display, 1) && pah_wl_proxy(window, display, 2), "popup parents");

    auto* child = wl_compositor_create_surface(g.compositor);
    input.child = child;
    auto* sub = wl_subcompositor_get_subsurface(g.subs, child, parent);
    auto* frame = wl_surface_frame(child);
    bool painted = false;
    const wl_callback_listener onFrame{[](void* value, wl_callback* cb, uint32_t) {
        *static_cast<bool*>(value) = true;
        wl_callback_destroy(cb);
    }};
    wl_callback_add_listener(frame, &onFrame, &painted);
    int fd = memfd_create("pyaudiohost-editor-test", MFD_CLOEXEC);
    require(fd >= 0 && ftruncate(fd, 4096) == 0, "editor buffer");
    auto* pool = wl_shm_create_pool(g.shm, fd, 4096);
    close(fd);
    auto* buffer = wl_shm_pool_create_buffer(pool, 0, 32, 32, 128, WL_SHM_FORMAT_XRGB8888);
    wl_shm_pool_destroy(pool);
    wl_surface_attach(child, buffer, 0, 0);
    wl_surface_damage(child, 0, 0, 32, 32);
    wl_surface_commit(child);
    while (!painted) require(wl_display_dispatch(display) >= 0, "compositor frame callback");
    if (observer) {
        Input background;
        auto* other = wl_display_get_registry(observer);
        const wl_registry_listener seats{
            [](void* data, wl_registry* reg, uint32_t id, const char* name, uint32_t version) {
                if (!std::strcmp(name, "wl_seat")) static_cast<Input*>(data)->bind(reg, id, version);
            }, [](void*, wl_registry*, uint32_t) {}
        };
        wl_registry_add_listener(other, &seats, &background);
        for (int i = 0; i < 3; ++i)
            require(wl_display_roundtrip(observer) >= 0, "observer input registration");
        require(background.pointer && background.keyboard, "observer seat capabilities");
        require(input.pointer && input.keyboard, "nested seat capabilities");
        std::puts("waiting for editor input");
        std::fflush(stdout);
        while (input.buttons != 3 || input.keys != 3)
            require(wl_display_dispatch(display) >= 0, "editor input");
        require(wl_display_roundtrip(observer) >= 0, "observer input flush");
        require(!background.keyEvents && !background.buttonEvents, "input reached inactive client");
        wl_registry_destroy(other);
    }
    // Hide and show the same subsurface. The input test observes both commits on Weston.
    wl_surface_attach(child, nullptr, 0, 0);
    wl_surface_commit(child);
    require(wl_display_roundtrip(display) >= 0, "unmap child");
    frame = wl_surface_frame(child);
    painted = false;
    wl_callback_add_listener(frame, &onFrame, &painted);
    wl_surface_attach(child, buffer, 0, 0);
    wl_surface_damage(child, 0, 0, 32, 32);
    wl_surface_commit(child);
    while (!painted) require(wl_display_dispatch(display) >= 0, "remap child");
    wl_buffer_destroy(buffer);
    wl_subsurface_destroy(sub);
    wl_surface_destroy(child);
    wl_shm_destroy(g.shm);
    wl_subcompositor_destroy(g.subs);
    wl_compositor_destroy(g.compositor);
    wl_registry_destroy(registry);
    require(wl_display_roundtrip(display) >= 0, "editor detach");
}

static void adoptSocket() {
    const char* runtime = std::getenv("XDG_RUNTIME_DIR");
    const char* name = std::getenv("WAYLAND_DISPLAY");
    require(runtime && name, "test compositor address");
    std::string path = *name == '/' ? name : std::string(runtime) + "/" + name;
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    require(path.size() < sizeof(address.sun_path), "test socket path length");
    std::memcpy(address.sun_path, path.c_str(), path.size() + 1);
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    require(fd >= 0 && connect(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) == 0,
            "inherited compositor connection");
    setenv("WAYLAND_SOCKET", std::to_string(fd).c_str(), 1);
    unsetenv("WAYLAND_DISPLAY");
    setenv("XDG_RUNTIME_DIR", "/nonexistent-pyaudiohost", 1);
}

int main(int argc, char** argv) {
    if (argc == 2 && !std::strcmp(argv[1], "--inherited")) adoptSocket();
    bool input = argc == 2 && !std::strcmp(argv[1], "--input");
    for (int i = 0; i < 2; ++i) {
        auto* first = pah_wl_connect();
        auto* window = pah_wl_create("Wayland editor", 320, 180);
        require(first && window, "window creation");
        auto* second = pah_wl_connect();
        require(second && second != first, "independent plug-in display");
        render(window, first, input && i == 0 ? second : nullptr);
        pah_wl_resize(window, 480, 240);
        int w{}, h{};
        require(pah_wl_poll(window, &w, &h) && w == 480 && h == 240, "editor resize");
        render(window, second);
        require(pah_wl_disconnect(first) == 0, "release display before parent");
        pah_wl_destroy(window);
        require(pah_wl_disconnect(second) == 0, "release parent before display");
    }
}
