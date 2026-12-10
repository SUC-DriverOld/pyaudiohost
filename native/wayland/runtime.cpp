#include "window.hpp"
#include "surfacedelegate.h"

#include <array>
#include <cerrno>
#include <cstdlib>
#include <map>
#include <memory>
#include <mutex>
#include <poll.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <system_error>
#include <thread>
#include <utility>

namespace {
using namespace Steinberg::Vst::EditorHost::Wayland;
using pah::Window;
using Slots = std::array<wl_proxy*, 3>;
using Connections = std::map<wl_display*, std::map<Window*, Slots>>;

[[noreturn]] void fail(int error) { throw std::system_error(error, std::generic_category()); }

struct Runtime {
    WaylandServerDelegate::IWaylandServer& server =
        WaylandServerDelegate::IWaylandServer::instance();
    std::mutex lifecycle, state;
    std::thread worker;
    wl_display* physical = nullptr;
    wl_event_queue* forwarded = nullptr;
    std::unique_ptr<WaylandClientContext> context;
    int serverFd = -1, wakeFd = -1;
    bool stopping = false, failed = false;
    bool inherited = false;
    std::map<Window*, std::unique_ptr<Window>> windows;
    Connections clients;

    ~Runtime() {
        std::unique_lock lock(state);
        stop(lock);
    }

    void wake() {
        if (wakeFd >= 0)
            while (eventfd_write(wakeFd, 1) < 0 && errno == EINTR) {}
    }

    void start() {
        if (failed) fail(EPIPE);
        if (physical) return;
        wakeFd = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
        if (wakeFd < 0) fail(errno);
        const bool adopting = std::getenv("WAYLAND_SOCKET") != nullptr;
        physical = wl_display_connect(nullptr);
        if (!physical) fail(errno);
        context = std::make_unique<WaylandClientContext>();
        if (!context->initWayland(physical)) fail(ENODEV);
        // The delegate creates compositor proxy wrappers on its assigned queue.
        forwarded = wl_display_create_queue(physical);
        if (!forwarded) fail(ENOMEM);
        serverFd = server.startup(context.get(), forwarded);
        if (serverFd < 0) fail(EIO);
        worker = std::thread([this] { run(); });
        inherited = adopting;
    }

    void commitParents() {
        for (auto& [key, window] : windows)
            if (window->open && window->configured) wl_surface_commit(window->surface);
    }

    bool step(std::unique_lock<std::mutex>& lock) {
        // Only the worker reads the session compositor. Nested plug-in displays
        // have independent sockets and may synchronously roundtrip during attached().
        if (wl_display_dispatch_queue_pending(physical, forwarded) < 0) return false;
        while (wl_display_prepare_read(physical) != 0)
            if (wl_display_dispatch_pending(physical) < 0) return false;
        server.flush();
        short events = POLLIN;
        if (wl_display_flush(physical) < 0) {
            if (errno != EAGAIN) {
                wl_display_cancel_read(physical);
                return false;
            }
            events |= POLLOUT;
        }
        pollfd fds[] = {{serverFd, POLLIN, 0}, {wl_display_get_fd(physical), events, 0},
                        {wakeFd, POLLIN, 0}};
        lock.unlock();
        int ready;
        do { ready = poll(fds, 3, -1); } while (ready < 0 && errno == EINTR);
        lock.lock();
        if (stopping || ready < 0 ||
            ((fds[0].revents | fds[1].revents | fds[2].revents) & (POLLERR | POLLHUP | POLLNVAL))) {
            wl_display_cancel_read(physical);
            return false;
        }
        if (fds[1].revents & POLLIN) {
            if (wl_display_read_events(physical) < 0) return false;
        } else {
            wl_display_cancel_read(physical);
        }
        if (fds[2].revents & POLLIN) {
            eventfd_t count;
            while (eventfd_read(wakeFd, &count) < 0 && errno == EINTR) {}
        }
        if (fds[0].revents & POLLIN) {
            if (wl_display_dispatch_pending(physical) < 0) return false;
            server.dispatch();
            commitParents();
        }
        return true;
    }

    void run() noexcept {
        std::unique_lock lock(state);
        try {
            while (!stopping && step(lock)) {}
        } catch (...) {}
        if (!stopping) {
            failed = true;
            for (auto& [display, cache] : clients) ::shutdown(wl_display_get_fd(display), SHUT_RDWR);
        }
    }

    void drop(Slots& slots) {
        for (auto it = slots.rbegin(); it != slots.rend(); ++it)
            if (*it) server.destroyProxy(std::exchange(*it, nullptr));
    }

    bool closeClient(Connections::iterator client) {
        for (auto& [window, slots] : client->second) drop(slots);
        auto* display = client->first;
        clients.erase(client);
        return server.closeClientConnection(display);
    }

    void removeWindow(Window* window) {
        for (auto& [display, cache] : clients) {
            auto entry = cache.find(window);
            if (entry != cache.end()) {
                drop(entry->second);
                cache.erase(entry);
            }
        }
        windows.erase(window);
    }

    void stop(std::unique_lock<std::mutex>& lock) {
        if (worker.joinable()) {
            stopping = true;
            wake();
            lock.unlock();
            worker.join();
            lock.lock();
        }
        while (!clients.empty()) closeClient(clients.begin());
        windows.clear();
        if (std::exchange(serverFd, -1) >= 0) server.shutdown();
        context.reset();
        if (forwarded) wl_event_queue_destroy(std::exchange(forwarded, nullptr));
        if (physical) wl_display_disconnect(std::exchange(physical, nullptr));
        if (wakeFd >= 0) close(std::exchange(wakeFd, -1));
        stopping = failed = inherited = false;
    }

    wl_proxy* proxy(Window* window, wl_display* display, int kind) {
        if (failed) fail(EPIPE);
        auto client = clients.find(display);
        if (client == clients.end() || !windows.contains(window) || kind < 0 || kind > 2)
            fail(EINVAL);
        if (!server.isClientConnected(display)) fail(EPIPE);
        auto& slot = client->second[window][kind];
        if (!slot) {
            if (kind == 0)
                slot = server.createProxy(display, reinterpret_cast<wl_proxy*>(window->surface),
                                          new SurfaceDelegate);
            else if (kind == 1)
                slot = server.createProxy(display, reinterpret_cast<wl_proxy*>(window->xdg),
                                          new XdgSurfaceDelegate);
            else
                slot = server.createProxy(display, reinterpret_cast<wl_proxy*>(window->top),
                                          new XdgToplevelDelegate);
            // createProxy can dispatch pending synchronized subsurface updates.
            commitParents();
        }
        return slot;
    }
};

// Keep one delegate across all native instances and across editors in a shared bridge.
Runtime& runtime() {
    static Runtime instance;
    return instance;
}

template<class R, class F>
R accessRuntime(R fallback, bool start, bool changed, F action) noexcept {
    try {
        auto& r = runtime();
        // Exclude new clients while the last owner wakes and joins the pump.
        std::lock_guard gate(r.lifecycle);
        std::unique_lock lock(r.state);
        R result = fallback;
        int error = 0;
        try {
            if (start) r.start();
            result = action(r);
        } catch (const std::system_error& ex) {
            error = ex.code().value();
        } catch (const std::bad_alloc&) {
            error = ENOMEM;
        } catch (...) {
            error = EIO;
        }
        // An inherited connection cannot be reopened by display name.
        if (r.windows.empty() && r.clients.empty() && (!r.inherited || r.failed)) r.stop(lock);
        else if (changed) r.wake();
        if (error) errno = error;
        return result;
    } catch (...) {
        errno = EIO;
        return fallback;
    }
}
} // namespace

#define PAH_EXPORT extern "C" __attribute__((visibility("default")))

PAH_EXPORT int pah_wl_has_inherited_session() noexcept {
    auto& r = runtime();
    std::lock_guard lock(r.state);
    return r.inherited && !r.failed;
}

PAH_EXPORT void* pah_wl_create(const char* title, int width, int height) noexcept {
    return accessRuntime<void*>(nullptr, true, true, [&](Runtime& r) {
        auto window = std::make_unique<Window>(*r.context, title ? title : "", width, height);
        auto* key = window.get();
        r.windows.emplace(key, std::move(window));
        return key;
    });
}

PAH_EXPORT int pah_wl_poll(void* handle, int* width, int* height) noexcept {
    return accessRuntime(0, false, false, [&](Runtime& r) {
        auto it = r.windows.find(static_cast<Window*>(handle));
        if (it == r.windows.end() || r.failed) return 0;
        if (width) *width = it->second->width;
        if (height) *height = it->second->height;
        return static_cast<int>(it->second->open);
    });
}

PAH_EXPORT void pah_wl_resize(void* handle, int w, int h) noexcept {
    accessRuntime(0, false, true, [&](Runtime& r) {
        auto it = r.windows.find(static_cast<Window*>(handle));
        if (it != r.windows.end() && !r.failed) it->second->resize(w, h);
        return 0;
    });
}

PAH_EXPORT void pah_wl_destroy(void* handle) noexcept {
    accessRuntime(0, false, true, [&](Runtime& r) {
        r.removeWindow(static_cast<Window*>(handle));
        return 0;
    });
}

PAH_EXPORT void* pah_wl_connect() noexcept {
    return accessRuntime<void*>(nullptr, true, true, [](Runtime& r) {
        auto* display = r.server.openClientConnection();
        if (!display) fail(EIO);
        try {
            r.clients.try_emplace(display);
        } catch (...) {
            r.server.closeClientConnection(display);
            throw;
        }
        return display;
    });
}

PAH_EXPORT int pah_wl_disconnect(void* display) noexcept {
    return accessRuntime(-1, false, true, [&](Runtime& r) {
        auto it = r.clients.find(static_cast<wl_display*>(display));
        if (it == r.clients.end()) fail(EINVAL);
        return r.closeClient(it) ? 0 : -1;
    });
}

PAH_EXPORT void* pah_wl_proxy(void* handle, void* display, int kind) noexcept {
    return accessRuntime<void*>(nullptr, false, true, [&](Runtime& r) {
        return r.proxy(static_cast<Window*>(handle), static_cast<wl_display*>(display), kind);
    });
}
