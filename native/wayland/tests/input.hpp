#pragma once

#include <wayland-client.h>
#include <cstring>
#include <cstdlib>
#include <unistd.h>

struct Input {
    wl_seat* seat{};
    wl_pointer* pointer{};
    wl_keyboard* keyboard{};
    wl_surface* child{};
    bool focused = false;
    unsigned buttons = 0, keys = 0;
    unsigned buttonEvents = 0, keyEvents = 0;

    static int event(const void* data, void* target, uint32_t, const wl_message* message,
                     wl_argument* args) {
        auto& self = *static_cast<Input*>(const_cast<void*>(data));
        if (std::atoi(message->signature) > static_cast<int>(wl_proxy_get_version(static_cast<wl_proxy*>(target))))
            std::abort();
        const char* name = message->name;
        if (target == self.pointer) {
            if (std::strcmp(name, "enter") == 0)
                self.focused = reinterpret_cast<wl_surface*>(args[1].o) == self.child;
            else if (std::strcmp(name, "leave") == 0)
                self.focused = false;
            else if (std::strcmp(name, "button") == 0 && args[2].u == 0x110) {
                ++self.buttonEvents;
                if (self.focused) self.buttons |= 1u << args[3].u;
            }
        } else if (std::strcmp(name, "keymap") == 0) {
            close(args[1].h);
        } else if (std::strcmp(name, "key") == 0 && args[2].u == 30) {
            ++self.keyEvents;
            self.keys |= 1u << args[3].u; // Linux KEY_A press and release
        }
        return 0;
    }

    static void capabilities(void* data, wl_seat* seat, uint32_t flags) {
        auto& self = *static_cast<Input*>(data);
        if ((flags & WL_SEAT_CAPABILITY_POINTER) && !self.pointer) {
            self.pointer = wl_seat_get_pointer(seat);
            wl_proxy_add_dispatcher(reinterpret_cast<wl_proxy*>(self.pointer), event, data, nullptr);
        }
        if ((flags & WL_SEAT_CAPABILITY_KEYBOARD) && !self.keyboard) {
            self.keyboard = wl_seat_get_keyboard(seat);
            wl_proxy_add_dispatcher(reinterpret_cast<wl_proxy*>(self.keyboard), event, data, nullptr);
        }
    }

    void bind(wl_registry* registry, uint32_t id, uint32_t version) {
        static const wl_seat_listener listener{capabilities, [](void*, wl_seat*, const char*) {}};
        seat = static_cast<wl_seat*>(wl_registry_bind(registry, id, &wl_seat_interface,
                                                     version < 5 ? version : 5));
        wl_seat_add_listener(seat, &listener, this);
    }

    ~Input() {
        if (pointer) {
            if (wl_pointer_get_version(pointer) >= WL_POINTER_RELEASE_SINCE_VERSION) wl_pointer_release(pointer);
            else wl_pointer_destroy(pointer);
        }
        if (keyboard) {
            if (wl_keyboard_get_version(keyboard) >= WL_KEYBOARD_RELEASE_SINCE_VERSION) wl_keyboard_release(keyboard);
            else wl_keyboard_destroy(keyboard);
        }
        if (seat) wl_seat_destroy(seat);
    }
};
