//-----------------------------------------------------------------------------
// Project     : VST SDK
//
// Category    : EditorHost
// Filename    : public.sdk/samples/vst-hosting/editorhost/source/platform/linux/wayland/clientcontext.cpp
// Created by  : Steinberg 10.2025
// Description : Implementation of WaylandServerDelegate::IWaylandClientContext
//
//-----------------------------------------------------------------------------
// This file is part of a Steinberg SDK. It is subject to the license terms
// in the LICENSE file found in the top-level directory of this distribution
// and at www.steinberg.net/sdklicenses.
// No part of the SDK, including this file, may be copied, modified, propagated,
// or distributed except according to the terms contained in the LICENSE file.
//-----------------------------------------------------------------------------

#include "clientcontext.h"
#include <utility>

#include <algorithm>
#include <cstdio>
#include <string_view>
#include <string>
#include <unordered_map>
#include <vector>

// Wayland globals
#include "linux-dmabuf-v1-client-protocol.h"
#include "wayland-client-protocol.h"
#include "xdg-decoration-unstable-v1-client-protocol.h"
#include "xdg-shell-client-protocol.h"

using namespace WaylandServerDelegate;

namespace Steinberg::Vst::EditorHost::Wayland {

//------------------------------------------------------------------------
using ContextListeners = std::vector<IContextListener*>;
using NamedWaylandOutput = std::pair<uint32_t, WaylandOutput>;
using WaylandOutputs = std::vector<NamedWaylandOutput>;
using StringType = std::string;

//------------------------------------------------------------------------
// WaylandGlobals
// https://wayland.freedesktop.org/docs/html/
// https://wayland-book.com/introduction.html
//------------------------------------------------------------------------
struct WaylandGlobals
{
	using WlInterfaceName = std::string;
	using Globals = std::unordered_map<uint32_t, WlInterfaceName>;

	wl_compositor* compositor {nullptr};
	wl_seat* seat {nullptr};
	wl_shm* shm {nullptr};
	std::vector<uint32_t> shmFormats;
	wl_subcompositor* subcompositor {nullptr};
	xdg_wm_base* wm_base {nullptr};
	zxdg_decoration_manager_v1* decorationManager {nullptr};
	zwp_linux_dmabuf_v1* dmabuf {nullptr};

	wl_registry* registry {};
	Globals objects; // Hold a map of all globals' interface names for better tracking!
};

//------------------------------------------------------------------------
static void handlePing (void* data, struct xdg_wm_base* xdg_wm_base, uint32_t serial)
{
	auto globals = reinterpret_cast<WaylandGlobals*> (data);
	xdg_wm_base_pong (globals->wm_base, serial);
}

//------------------------------------------------------------------------
static void addXdgWmBaseListener (WaylandGlobals& globals)
{
	static const struct xdg_wm_base_listener xdgWmBaseListener = {
	    .ping = handlePing,
	};

	xdg_wm_base_add_listener (globals.wm_base, &xdgWmBaseListener, &globals);
}

//------------------------------------------------------------------------
static void handleGlobal (void* data, struct wl_registry* registry, uint32_t name,
                          const char* interface, uint32_t version)
{
	auto& globals = *reinterpret_cast<WaylandGlobals*> (data);
	globals.objects.insert ({name, {interface}});
	if (std::string_view (interface) == wl_compositor_interface.name)
	{
		static constexpr uint32_t kVersion = 6;
		void* object = wl_registry_bind (registry, name, &wl_compositor_interface,
		                                 std::min (kVersion, version));
		auto compositor = reinterpret_cast<wl_compositor*> (object);
		globals.compositor = compositor;
		return;
	}
	if (std::string_view (interface) == wl_subcompositor_interface.name)
	{
		static constexpr uint32_t kVersion = 1;
		void* object = wl_registry_bind (registry, name, &wl_subcompositor_interface,
		                                 std::min (kVersion, version));
		auto subcompositor = reinterpret_cast<wl_subcompositor*> (object);
		globals.subcompositor = subcompositor;
		return;
	}
	if (std::string_view (interface) == wl_shm_interface.name)
	{
		static constexpr uint32_t kVersion = 1;
		void* object =
		    wl_registry_bind (registry, name, &wl_shm_interface, std::min (kVersion, version));
		auto shm = reinterpret_cast<wl_shm*> (object);
		globals.shm = shm;
		static const wl_shm_listener listener {
		    [] (void* data, wl_shm*, uint32_t format) {
			    auto& formats = static_cast<WaylandGlobals*> (data)->shmFormats;
			    formats.push_back (format);
		    }
		};
		wl_shm_add_listener (shm, &listener, &globals);
		return;
	}
    if (std::string_view (interface) == zxdg_decoration_manager_v1_interface.name) {
        globals.decorationManager = static_cast<zxdg_decoration_manager_v1*> (
            wl_registry_bind (registry, name, &zxdg_decoration_manager_v1_interface, 1));
        return;
    }
	if (std::string_view (interface) == xdg_wm_base_interface.name)
	{
		static constexpr uint32_t kVersion = 6;
		void* object =
		    wl_registry_bind (registry, name, &xdg_wm_base_interface, std::min (kVersion, version));
		auto wm_base = reinterpret_cast<xdg_wm_base*> (object);
		globals.wm_base = wm_base;
		return;
	}
	if (std::string_view (interface) == wl_seat_interface.name)
	{
		static constexpr uint32_t kVersion = 8;
		void* object =
		    wl_registry_bind (registry, name, &wl_seat_interface, std::min (kVersion, version));
		auto seat = reinterpret_cast<wl_seat*> (object);
		globals.seat = seat;
		return;
	}
	if (std::string_view (interface) == wl_output_interface.name)
	{
		// We bind outputs in the WaylandClientContext
		/*
		static constexpr uint32_t kVersion = 3;
		void* object =
		    wl_registry_bind (registry, name, &wl_output_interface, std::min (kVersion, version));
		auto output = reinterpret_cast<wl_output*> (object);
		return;
		*/
	}
	if (std::string_view (interface) == zwp_linux_dmabuf_v1_interface.name)
	{
		static constexpr uint32_t kVersion = 4;
		void* object = wl_registry_bind (registry, name, &zwp_linux_dmabuf_v1_interface,
		                                 std::min (kVersion, version));
		auto dmabuf = reinterpret_cast<zwp_linux_dmabuf_v1*> (object);
		globals.dmabuf = dmabuf;
		return;
	}
}

//------------------------------------------------------------------------
static void handleGlobalRemove (void* data, struct wl_registry* registry, uint32_t name)
{
	auto globals = reinterpret_cast<WaylandGlobals*> (data);
	const auto iter = globals->objects.find (name);
	if (iter == globals->objects.end ())
		return;

	globals->objects.erase (iter);
}

//------------------------------------------------------------------------
static bool bindGlobals (wl_display* display, WaylandGlobals& globals)
{
	if (!display)
		return false;

	static const struct wl_registry_listener registry_listener = {
	    .global = handleGlobal, .global_remove = handleGlobalRemove,
	};

	auto registry = globals.registry = wl_display_get_registry (display);
	wl_registry_add_listener (registry, &registry_listener, &globals);

	// Roundtrip to call the listener's callbacks.
	if (wl_display_roundtrip (display) < 0 || !globals.wm_base || !globals.compositor ||
	    !globals.subcompositor || !globals.shm)
		return false;

	addXdgWmBaseListener (globals);

	return true;
}

//------------------------------------------------------------------------
// WaylandClientContext::Impl
//------------------------------------------------------------------------
struct WaylandClientContext::Impl
{
	wl_display* display = nullptr;
	WaylandGlobals globals;
	WaylandOutputs outputs;
	wl_registry* outputRegistry {};
	ContextListeners contextListeners;
	uint32_t seatCapabilities = 0;
	StringType seatName;

	void setSeatCapabilities (int capabilities);
	void notifyListeners (IContextListener::ChangeType changeType);

	void addWaylandOutput (uint32_t name, wl_output* out);
	void removeWaylandOutput (uint32_t name);
	void addRegistryListener ();
	void addSeatListener ();
	void addOutputListener (wl_output*);
};

//------------------------------------------------------------------------
void WaylandClientContext::Impl::setSeatCapabilities (int capabilities)
{
	seatCapabilities = capabilities;
	// seatCapabilities &= ~(WL_SEAT_CAPABILITY_KEYBOARD);
	notifyListeners (IContextListener::kSeatCapabilitiesChanged);
}

//------------------------------------------------------------------------
void WaylandClientContext::Impl::notifyListeners (IContextListener::ChangeType changeType)
{
	for (auto& el : contextListeners)
		el->contextChanged (changeType);
}

//------------------------------------------------------------------------
void WaylandClientContext::Impl::addWaylandOutput (uint32_t name, wl_output* output)
{
	auto owner = std::shared_ptr<wl_output> (output, [] (wl_output* proxy) {
		if (wl_output_get_version (proxy) >= WL_OUTPUT_RELEASE_SINCE_VERSION)
			wl_output_release (proxy);
		else
			wl_output_destroy (proxy);
	});
	outputs.push_back ({name, {output}});
	outputs.back ().second.owner = std::move (owner);
	addOutputListener (output);
	notifyListeners (IContextListener::kOutputsChanged);
}

//------------------------------------------------------------------------
void WaylandClientContext::Impl::removeWaylandOutput (uint32_t name)
{
	auto iter = std::find_if (outputs.begin (), outputs.end (),
	                          [name] (const auto& el) { return el.first == name; });

	if (iter == outputs.end ())
		return;

	// Keep the global's bind data valid until all listeners have unregistered it.
	auto removedOwner = std::move (iter->second.owner);
	outputs.erase (iter);
	notifyListeners (IContextListener::kOutputsChanged);
}

//------------------------------------------------------------------------
void WaylandClientContext::Impl::addRegistryListener ()
{
	static const struct wl_registry_listener registry_listener = {
	    .global =
	        [] (void* data, struct wl_registry* registry, uint32_t name, const char* interface,
	            uint32_t version) {
		        // We only track outputs here for now
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        if (std::string_view (interface) == wl_output_interface.name)
		        {
			        static constexpr uint32_t kVersion = 3;
			        void* object = wl_registry_bind (registry, name, &wl_output_interface,
			                                         std::min (kVersion, version));
			        auto output = reinterpret_cast<wl_output*> (object);
			        self->addWaylandOutput (name, output);
			        return;
		        }

	        },
	    .global_remove =
	        [] (void* data, struct wl_registry* registry, uint32_t name) {
		        // We only track outputs here for now
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        self->removeWaylandOutput (name);
	        },
	};

	auto registry = outputRegistry = wl_display_get_registry (display);
	wl_registry_add_listener (registry, &registry_listener, this);
}

//------------------------------------------------------------------------
void WaylandClientContext::Impl::addSeatListener ()
{
	static const struct wl_seat_listener listener = {
	    .capabilities =
	        [] (void* data, struct wl_seat* wl_seat, uint32_t capabilities) {
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        self->setSeatCapabilities (capabilities);
	        },
	    .name =
	        [] (void* data, struct wl_seat* wl_seat, const char* name) {
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        if (name)
			        self->seatName = name;
	        }};

	wl_seat_add_listener (globals.seat, &listener, this);
}

//------------------------------------------------------------------------
void WaylandClientContext::Impl::addOutputListener (wl_output* output)
{
	static const wl_output_listener listener = {
	    .geometry =
	        [] (void* data, wl_output* wl_output, int32_t x, int32_t y, int32_t physical_width,
	            int32_t physical_height, int32_t subpixel, const char* make, const char* model,
	            int32_t transform) {
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        auto iter = std::find_if (
		            self->outputs.begin (), self->outputs.end (),
		            [wl_output] (const auto& el) { return el.second.handle == wl_output; });

		        if (iter != self->outputs.end ())
		        {
			        WaylandOutput& output = iter->second;
			        output.handle = wl_output;
			        output.x = x;
			        output.y = y;
			        output.physicalWidth = physical_width;
			        output.physicalHeight = physical_height;
			        output.subPixelOrientation = subpixel;
			        output.transformType = transform;
			        std::snprintf (output.manufacturer, sizeof (output.manufacturer), "%s", make);
			        std::snprintf (output.model, sizeof (output.model), "%s", model);
		        }
	        },

	    .mode =
	        [] (void* data, wl_output* wl_output, uint32_t flags, int32_t width, int32_t height,
	            int32_t refresh) {
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        auto iter = std::find_if (
		            self->outputs.begin (), self->outputs.end (),
		            [wl_output] (const auto& el) { return el.second.handle == wl_output; });

		        if (iter != self->outputs.end ())
		        {
			        auto& output = iter->second;
			        output.width = width;
			        output.height = height;
			        output.refreshRate = refresh;
		        }
	        },

	    .done =
	        [] (void* data, wl_output* wl_output) {
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        self->notifyListeners (IContextListener::kOutputsChanged);
	        },

	    .scale =
	        [] (void* data, wl_output* wl_output, int32_t factor) {
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
		        auto iter = std::find_if (
		            self->outputs.begin (), self->outputs.end (),
		            [wl_output] (const auto& el) { return el.second.handle == wl_output; });

		        if (iter != self->outputs.end ())
		        {
			        auto& output = iter->second;
			        output.scaleFactor = factor;
		        }
	        },

	    .name =
	        [] (void* data, wl_output* wl_output, const char* name) {
		        // Hmm, was never called.
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
	        },

	    .description =
	        [] (void* data, wl_output* wl_output, const char* description) {
		        // Hmm, was never called.
		        auto self = reinterpret_cast<WaylandClientContext::Impl*> (data);
	        },
	};

	wl_output_add_listener (output, &listener, this);
}

//------------------------------------------------------------------------
// WaylandClientContext
//------------------------------------------------------------------------
WaylandClientContext::WaylandClientContext ()
{
	impl = std::make_unique<Impl> ();
}

//------------------------------------------------------------------------
WaylandClientContext::~WaylandClientContext ()
{
    impl->outputs.clear ();
    auto& g = impl->globals;
    if (g.dmabuf) zwp_linux_dmabuf_v1_destroy (g.dmabuf);
    if (g.seat) wl_seat_destroy (g.seat);
    if (g.shm) wl_shm_destroy (g.shm);
    if (g.decorationManager) zxdg_decoration_manager_v1_destroy (g.decorationManager);
    if (g.wm_base) xdg_wm_base_destroy (g.wm_base);
    if (g.subcompositor) wl_subcompositor_destroy (g.subcompositor);
    if (g.compositor) wl_compositor_destroy (g.compositor);
    if (impl->outputRegistry) wl_registry_destroy (impl->outputRegistry);
    if (g.registry) wl_registry_destroy (g.registry);
}
//------------------------------------------------------------------------
bool WaylandClientContext::initWayland (wl_display* display)
{
	impl->display = display;
	if (!bindGlobals (display, impl->globals)) return false;

	impl->addRegistryListener ();
	if (impl->globals.seat) impl->addSeatListener ();

	// Initializes seat capabilities, outputs etc.
	if (wl_display_roundtrip (impl->display) < 0) return false;

	return wl_display_roundtrip (impl->display) >= 0;
}

//------------------------------------------------------------------------
bool WaylandClientContext::addListener (IContextListener* listener)
{
	if (!listener)
		return false;

	impl->contextListeners.push_back (listener);
	return true;
}

//------------------------------------------------------------------------
bool WaylandClientContext::removeListener (IContextListener* listener)
{
	const auto found = [listener] (const auto el) { return el == listener; };

	auto iter =
	    std::find_if (impl->contextListeners.begin (), impl->contextListeners.end (), found);
	if (iter == impl->contextListeners.end ())
		return false;

	impl->contextListeners.erase (iter);
	return true;
}

//------------------------------------------------------------------------
zxdg_decoration_manager_v1* WaylandClientContext::getDecorationManager () const
{
    return impl->globals.decorationManager;
}

wl_compositor* WaylandClientContext::getCompositor () const
{
	return impl->globals.compositor;
}

//------------------------------------------------------------------------
wl_subcompositor* WaylandClientContext::getSubCompositor () const
{
	return impl->globals.subcompositor;
}

//------------------------------------------------------------------------
wl_shm* WaylandClientContext::getSharedMemory () const
{
	return impl->globals.shm;
}

//------------------------------------------------------------------------
const std::vector<uint32_t>& WaylandClientContext::getShmFormats () const
{
	return impl->globals.shmFormats;
}

//------------------------------------------------------------------------
wl_seat* WaylandClientContext::getSeat () const
{
	return impl->globals.seat;
}

//------------------------------------------------------------------------
xdg_wm_base* WaylandClientContext::getWindowManager () const
{
	return impl->globals.wm_base;
}

//------------------------------------------------------------------------
uint32_t WaylandClientContext::getSeatCapabilities () const
{
	return impl->seatCapabilities;
}

//------------------------------------------------------------------------
const char* WaylandClientContext::getSeatName () const
{
	return impl->seatName.data ();
}

//------------------------------------------------------------------------
int WaylandClientContext::countOutputs () const
{
	return impl->outputs.size ();
}

//------------------------------------------------------------------------
zwp_linux_dmabuf_v1* WaylandClientContext::getDmaBuffer () const
{
	return impl->globals.dmabuf;
}

//------------------------------------------------------------------------
const WaylandOutput& WaylandClientContext::getOutput (int index) const
{
	if (index < impl->outputs.size ())
		return impl->outputs[index].second;

	static WaylandOutput output {};
	return output;
}

//------------------------------------------------------------------------
} // namespace Steinberg::Vst::EditorHost::Wayland
