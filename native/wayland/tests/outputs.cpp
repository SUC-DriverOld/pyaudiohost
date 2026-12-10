// Exercise output enumeration and binding across removal of the first physical output.
#include "wayland-server-delegate/iwaylandclientcontext.h"
#include "wayland-server-delegate/iwaylandserver.h"
#include <wayland-client.h>
#include <cstdio>
#include <memory>
#include <cstdlib>
#include <cstring>
#include <vector>

using namespace WaylandServerDelegate;

static void require(bool value, const char* message) {
    if (!value) { std::fprintf(stderr, "%s\n", message); std::exit(1); }
}

struct Context : IWaylandClientContext {
    std::vector<WaylandOutput> outputs;
    IContextListener* listener = nullptr;
    bool addListener(IContextListener* l) override { listener = l; return true; }
    bool removeListener(IContextListener*) override { listener = nullptr; return true; }
    wl_compositor* getCompositor() const override { return nullptr; }
    wl_subcompositor* getSubCompositor() const override { return nullptr; }
    wl_shm* getSharedMemory() const override { return nullptr; }
    const std::vector<uint32_t>& getShmFormats() const override {
        static const std::vector<uint32_t> empty;
        return empty;
    }
    wl_seat* getSeat() const override { return nullptr; }
    uint32_t getSeatCapabilities() const override { return 0; }
    const char* getSeatName() const override { return ""; }
    xdg_wm_base* getWindowManager() const override { return nullptr; }
    zwp_linux_dmabuf_v1* getDmaBuffer() const override { return nullptr; }
    int countOutputs() const override { return static_cast<int>(outputs.size()); }
    const WaylandOutput& getOutput(int index) const override { return outputs.at(index); }
};

struct Registry {
    std::vector<uint32_t> names;
    uint32_t removed = 0;
    static void add(void* data, wl_registry*, uint32_t name, const char* type, uint32_t) {
        if (!std::strcmp(type, "wl_output")) static_cast<Registry*>(data)->names.push_back(name);
    }
    static void remove(void* data, wl_registry*, uint32_t name) {
        static_cast<Registry*>(data)->removed = name;
    }
};

static wl_output* bind(wl_registry* registry, uint32_t name, uint32_t version, int& width) {
    static const wl_output_listener listener{
        [](void*, wl_output*, int32_t, int32_t, int32_t, int32_t, int32_t,
           const char*, const char*, int32_t) {},
        [](void* data, wl_output*, uint32_t, int32_t w, int32_t, int32_t) {
            *static_cast<int*>(data) = w;
        }, [](void*, wl_output* o) { require(wl_output_get_version(o) >= 2, "v1 output done"); },
        [](void*, wl_output* o, int32_t) { require(wl_output_get_version(o) >= 2, "v1 output scale"); }
    };
    auto* output = static_cast<wl_output*>(wl_registry_bind(registry, name, &wl_output_interface, version));
    wl_output_add_listener(output, &listener, &width);
    return output;
}

int main() {
    auto* physical = wl_display_connect(nullptr);
    require(physical, "physical display");
    Context context;
    for (int width : {1920, 2560}) {
        auto* proxy = wl_proxy_create(reinterpret_cast<wl_proxy*>(physical), &wl_output_interface);
        require(proxy, "physical output identity");
        auto& output = context.outputs.emplace_back();
        output.handle = reinterpret_cast<wl_output*>(proxy);
        output.owner.reset(output.handle, [](wl_output* p) {
            wl_proxy_destroy(reinterpret_cast<wl_proxy*>(p));
        });
        output.width = width;
    }
    std::weak_ptr<wl_output> removed = context.outputs.front().owner;
    auto& server = IWaylandServer::instance();
    require(server.startup(&context, nullptr) >= 0, "delegate startup");
    auto* client = server.openClientConnection();
    require(client, "nested display");
    auto step = [&] {
        require(wl_display_flush(client) >= 0, "flush client requests");
        server.dispatch();
        server.flush();
        require(wl_display_dispatch(client) >= 0, "dispatch output events");
    };
    auto* registry = wl_display_get_registry(client);
    Registry observed;
    const wl_registry_listener globals{Registry::add, Registry::remove};
    wl_registry_add_listener(registry, &globals, &observed);
    step();
    require(observed.names.size() == 2, "two nested outputs");
    int original = 0, rebound = 0;
    int removedWidth = 0;
    auto* removedBinding = bind(registry, observed.names[0], 3, removedWidth);
    auto* firstBinding = bind(registry, observed.names[1], 1, original);
    step();
    require(original == 2560, "initial output properties");
    require(removedWidth == 1920, "removed output initially bound");
    context.outputs.erase(context.outputs.begin());
    context.outputs[0].width = 3840;
    context.listener->contextChanged(IContextListener::kOutputsChanged);
    step();
    require(observed.removed == observed.names[0] && original == 3840, "surviving output update");
    require(!removed.expired(), "bound output survived global removal");
    wl_output_release(removedBinding);
    require(wl_display_flush(client) >= 0, "flush release");
    server.dispatch();
    require(removed.expired(), "final downstream release reclaimed output");
    auto* newBinding = bind(registry, observed.names[1], 2, rebound);
    step();
    require(rebound == 3840, "surviving output rebind");
    wl_output_destroy(newBinding);
    wl_output_destroy(firstBinding);
    wl_registry_destroy(registry);
    server.closeClientConnection(client);
    std::weak_ptr<wl_output> unbound = context.outputs.front().owner;
    {
        auto untilUnregistered = context.outputs.front().owner;
        context.outputs.clear();
        context.listener->contextChanged(IContextListener::kOutputsChanged);
    }
    require(unbound.expired(), "unbound output reclaimed on removal");
    server.shutdown();
    wl_display_disconnect(physical);
}
