#pragma once

#include "clientcontext.h"
#include "xdg-shell-client-protocol.h"
#include "xdg-decoration-unstable-v1-client-protocol.h"
#include <wayland-client.h>
#include <algorithm>
#include <array>
#include <cstdint>
#include <stdexcept>
#include <sys/mman.h>
#include <unistd.h>

namespace pah {
using Steinberg::Vst::EditorHost::Wayland::WaylandClientContext;

class Window {
public:
    bool open = true;
    bool configured = false;
    int width, height;
    wl_surface* surface = nullptr;
    xdg_surface* xdg = nullptr;
    xdg_toplevel* top = nullptr;

    Window(WaylandClientContext& context, const char* title, int w, int h)
        : width(w), height(h), shm(context.getSharedMemory()) {
        if (!valid(w, h)) throw std::invalid_argument("Invalid Wayland editor size");
        try {
            surface = wl_compositor_create_surface(context.getCompositor());
            if (!surface) throw std::runtime_error("wl_surface creation failed");
            xdg = xdg_wm_base_get_xdg_surface(context.getWindowManager(), surface);
            if (!xdg || xdg_surface_add_listener(xdg, &surfaceListener, this) < 0)
                throw std::runtime_error("xdg_surface setup failed");
            top = xdg_surface_get_toplevel(xdg);
            if (!top || xdg_toplevel_add_listener(top, &topListener, this) < 0)
                throw std::runtime_error("xdg_toplevel setup failed");
            xdg_toplevel_set_title(top, title);
            xdg_toplevel_set_app_id(top, "pyaudiohost");
            if (auto* manager = context.getDecorationManager()) {
                decoration = zxdg_decoration_manager_v1_get_toplevel_decoration(manager, top);
                if (decoration)
                    zxdg_toplevel_decoration_v1_set_mode(
                        decoration, ZXDG_TOPLEVEL_DECORATION_V1_MODE_SERVER_SIDE);
            }
            wl_surface_commit(surface); // Request initial configure before attaching a buffer.
        } catch (...) {
            clear();
            throw;
        }
    }

    ~Window() { clear(); }
    Window(const Window&) = delete;
    Window& operator=(const Window&) = delete;

    void resize(int w, int h) {
        if (!open || !valid(w, h) || (w == width && h == height)) return;
        width = w;
        height = h;
        present();
    }

private:
    wl_shm* shm;
    zxdg_toplevel_decoration_v1* decoration = nullptr;
    std::array<wl_buffer*, 2> buffers{};
    int pendingWidth = 0, pendingHeight = 0;
    int shownWidth = 0, shownHeight = 0;

    static bool valid(int w, int h) { return w > 0 && w < 16384 && h > 0 && h < 16384; }

    wl_buffer* background() const {
        // A zero-filled XRGB buffer maps the parent; the plug-in paints on its subsurface.
        const int bytes = width * height * 4;
        int fd = memfd_create("pyaudiohost-window", MFD_CLOEXEC);
        if (fd < 0) return nullptr;
        auto* pool = ftruncate(fd, bytes) == 0 ? wl_shm_create_pool(shm, fd, bytes) : nullptr;
        close(fd);
        if (!pool) return nullptr;
        auto* buffer = wl_shm_pool_create_buffer(pool, 0, width, height, width * 4,
                                                 WL_SHM_FORMAT_XRGB8888);
        wl_shm_pool_destroy(pool);
        return buffer;
    }

    void present() {
        if (!open || !configured || (width == shownWidth && height == shownHeight)) return;
        auto slot = std::find(buffers.begin(), buffers.end(), nullptr);
        if (slot == buffers.end()) return; // A release presents the latest requested size.
        auto* buffer = background();
        if (!buffer || wl_buffer_add_listener(buffer, &bufferListener, this) < 0) {
            if (buffer) wl_buffer_destroy(buffer);
            open = false;
            return;
        }
        *slot = buffer;
        xdg_surface_set_window_geometry(xdg, 0, 0, width, height);
        wl_surface_attach(surface, buffer, 0, 0);
        wl_surface_damage(surface, 0, 0, width, height);
        wl_surface_commit(surface);
        shownWidth = width;
        shownHeight = height;
    }

    static void releaseBuffer(void* data, wl_buffer* buffer) {
        auto& self = *static_cast<Window*>(data);
        auto slot = std::find(self.buffers.begin(), self.buffers.end(), buffer);
        if (slot != self.buffers.end()) *slot = nullptr;
        wl_buffer_destroy(buffer);
        self.present();
    }

    static void suggestSize(void* data, xdg_toplevel*, int32_t w, int32_t h, wl_array*) {
        auto& self = *static_cast<Window*>(data);
        self.pendingWidth = w;
        self.pendingHeight = h;
    }
    static void configure(void* data, xdg_surface* role, uint32_t serial) {
        auto& self = *static_cast<Window*>(data);
        xdg_surface_ack_configure(role, serial);
        self.configured = true;
        const int w = self.pendingWidth > 0 ? self.pendingWidth : self.width;
        const int h = self.pendingHeight > 0 ? self.pendingHeight : self.height;
        self.pendingWidth = self.pendingHeight = 0;
        if (valid(w, h)) {
            self.width = w;
            self.height = h;
        }
        self.present();
    }
    static void closeRequested(void* data, xdg_toplevel*) {
        static_cast<Window*>(data)->open = false;
    }
    inline static constexpr wl_buffer_listener bufferListener{releaseBuffer};
    inline static constexpr xdg_surface_listener surfaceListener{configure};
    inline static constexpr xdg_toplevel_listener topListener{
        suggestSize,
        closeRequested,
        [](void*, xdg_toplevel*, int32_t, int32_t) {},
        [](void*, xdg_toplevel*, wl_array*) {},
    };

    void clear() {
        if (decoration) zxdg_toplevel_decoration_v1_destroy(decoration);
        if (top) xdg_toplevel_destroy(top);
        if (xdg) xdg_surface_destroy(xdg);
        if (surface) wl_surface_destroy(surface);
        for (auto* buffer : buffers)
            if (buffer) wl_buffer_destroy(buffer);
    }
};
} // namespace pah
