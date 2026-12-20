// Copyright © SixtyFPS GmbH <info@slint.dev>
// SPDX-License-Identifier: GPL-3.0-only OR LicenseRef-Slint-Royalty-free-2.0 OR LicenseRef-Slint-Software-3.0

// cSpell: ignore glcontext glprobe webglcontextlost webglcontextrestored
use std::rc::Rc;
#[cfg(supports_opengl)]
use std::rc::Weak;
use std::sync::Arc;

#[cfg(feature = "renderer-femtovg-wgpu")]
use i_slint_core::graphics::RequestedGraphicsAPI;
#[cfg(supports_opengl)]
use i_slint_core::graphics::RequestedOpenGLVersion;
use i_slint_core::platform::PlatformError;
use i_slint_core::renderer::{DrawOutcome, Renderer};
#[cfg(supports_opengl)]
use i_slint_renderer_femtovg::{FemtoVGOpenGLRendererExt, opengl};
use i_slint_renderer_femtovg::{FemtoVGRenderer, FemtoVGRendererExt};

use winit::event_loop::ActiveEventLoop;
#[cfg(all(target_arch = "wasm32", supports_opengl))]
use winit::platform::web::WindowExtWebSys;

use super::WinitCompatibleRenderer;

#[cfg(all(supports_opengl, not(target_arch = "wasm32")))]
mod glcontext;
#[cfg(all(supports_opengl, target_os = "windows"))]
mod glprobe;

#[cfg(all(supports_opengl, target_os = "windows"))]
const OPENGL_2_REQUIRED: &str = "The FemtoVG renderer requires an OpenGL 2.0 driver";

#[cfg(supports_opengl)]
pub struct GlutinFemtoVGRenderer {
    renderer: FemtoVGRenderer<opengl::OpenGLBackend>,
    _requested_opengl_version: Option<RequestedOpenGLVersion>,
    _shared_backend_data_weak: Weak<crate::SharedBackendData>,
}

#[cfg(supports_opengl)]
impl GlutinFemtoVGRenderer {
    pub fn new_suspended(
        shared_backend_data: &Rc<crate::SharedBackendData>,
    ) -> Result<Box<dyn WinitCompatibleRenderer>, PlatformError> {
        // Bail out before a window is created, so that the backend can still fall back to
        // another renderer (#13762).
        let requested_opengl_version = shared_backend_data
            .requested_graphics_api
            .as_ref()
            .map(RequestedOpenGLVersion::try_from)
            .transpose()?;
        #[cfg(target_os = "windows")]
        {
            let desktop_opengl_required =
                matches!(requested_opengl_version, Some(RequestedOpenGLVersion::OpenGL(_)));
            if !desktop_opengl_required && !glprobe::opengl_2_available() {
                return Err(OPENGL_2_REQUIRED.into());
            }
        }

        #[cfg(target_arch = "wasm32")]
        if !opengl::webgl2_available() {
            return Err(opengl::WEBGL2_REQUIRED.into());
        }

        Ok(Box::new(Self {
            renderer: FemtoVGRenderer::new_suspended(),
            _requested_opengl_version: requested_opengl_version,
            _shared_backend_data_weak: Rc::downgrade(shared_backend_data),
        }))
    }
}

#[cfg(supports_opengl)]
impl super::WinitCompatibleRenderer for GlutinFemtoVGRenderer {
    fn render(&self, _window: &i_slint_core::api::Window) -> Result<DrawOutcome, PlatformError> {
        self.renderer.render().map(|()| DrawOutcome::Success)
    }

    fn as_core_renderer(&self) -> &dyn Renderer {
        &self.renderer
    }

    fn resume(
        &self,
        active_event_loop: &ActiveEventLoop,
        window_attributes: winit::window::WindowAttributes,
        _window_adapter_weak: std::rc::Weak<crate::winitwindowadapter::WinitWindowAdapter>,
    ) -> Result<Arc<winit::window::Window>, PlatformError> {
        #[cfg(not(target_arch = "wasm32"))]
        let (winit_window, opengl_context) = glcontext::OpenGLContext::new_context(
            window_attributes,
            active_event_loop,
            self._requested_opengl_version.clone(),
        )?;

        #[cfg(target_arch = "wasm32")]
        let winit_window = Arc::new(active_event_loop.create_window(window_attributes).map_err(
            |winit_os_error| {
                PlatformError::from(format!(
                    "FemtoVG Renderer: Could not create winit window wrapper for DOM canvas: {}",
                    winit_os_error
                ))
            },
        )?);

        #[cfg(target_family = "wasm")]
        let html_canvas = winit_window
            .canvas()
            .ok_or_else(|| "FemtoVG Renderer: winit didn't return a canvas")?;

        self.renderer.set_opengl_context(
            #[cfg(not(target_arch = "wasm32"))]
            opengl_context,
            #[cfg(target_arch = "wasm32")]
            html_canvas.clone(),
        )?;

        #[cfg(target_family = "wasm")]
        self.setup_webgl_context_loss_handlers(winit_window.id(), html_canvas);

        Ok(winit_window)
    }

    fn suspend(&self) -> Result<(), PlatformError> {
        self.renderer.clear_graphics_context()
    }
}

#[cfg(all(supports_opengl, target_family = "wasm"))]
impl GlutinFemtoVGRenderer {
    fn setup_webgl_context_loss_handlers(
        &self,
        window_id: winit::window::WindowId,
        html_canvas: web_sys::HtmlCanvasElement,
    ) {
        use wasm_bindgen::JsCast;
        use wasm_bindgen::closure::Closure;

        let add_listener = |name, closure: Closure<dyn Fn(web_sys::WebGlContextEvent)>| {
            html_canvas
                .add_event_listener_with_callback(name, closure.as_ref().unchecked_ref())
                .unwrap();
            closure.forget();
        };

        add_listener(
            "webglcontextlost",
            Closure::wrap(Box::new({
                let shared_backend_data_weak = self._shared_backend_data_weak.clone();
                move |event: web_sys::WebGlContextEvent| {
                    let Some(window_adapter) = shared_backend_data_weak
                        .upgrade()
                        .and_then(|backend_data| backend_data.window_by_id(window_id))
                    else {
                        return;
                    };
                    i_slint_core::debug_log!(
                        "Slint: Suspending renderer due to WebGL context loss"
                    );
                    let this = (window_adapter.renderer() as &dyn std::any::Any)
                        .downcast_ref::<Self>()
                        .unwrap();
                    let _ = this.renderer.clear_graphics_context().ok();
                    // Preventing default is the way to make sure the browser sends a webglcontextrestored event
                    // when the context is back.
                    event.prevent_default();
                }
            }) as Box<dyn Fn(web_sys::WebGlContextEvent)>),
        );
        add_listener(
            "webglcontextrestored",
            Closure::wrap(Box::new({
                let shared_backend_data_weak = self._shared_backend_data_weak.clone();
                let html_canvas = html_canvas.clone();
                move |_event: web_sys::WebGlContextEvent| {
                    let Some(window_adapter) = shared_backend_data_weak
                        .upgrade()
                        .and_then(|backend_data| backend_data.window_by_id(window_id))
                    else {
                        return;
                    };
                    i_slint_core::debug_log!(
                        "Slint: Restoring renderer due to WebGL context restoration"
                    );
                    let this = (window_adapter.renderer() as &dyn std::any::Any)
                        .downcast_ref::<Self>()
                        .unwrap();
                    if this.renderer.set_opengl_context(html_canvas.clone()).is_ok() {
                        use i_slint_core::platform::WindowAdapter;
                        window_adapter.request_redraw();
                        let _ = window_adapter.draw().ok();
                    }
                }
            }) as Box<dyn Fn(web_sys::WebGlContextEvent)>),
        );
    }
}

#[cfg(feature = "renderer-femtovg-wgpu")]
fn wgpu_backends_to_avoid() -> i_slint_core::graphics::wgpu_30::wgpu::Backends {
    // On WASM keep GL so wgpu can fall through to WebGL when WebGPU is missing.
    #[cfg(not(target_arch = "wasm32"))]
    {
        i_slint_core::graphics::wgpu_30::default_backends_to_avoid()
    }
    #[cfg(target_arch = "wasm32")]
    {
        i_slint_core::graphics::wgpu_30::wgpu::Backends::empty()
    }
}

#[cfg(feature = "renderer-femtovg-wgpu")]
pub struct WGPUFemtoVGRenderer {
    renderer: FemtoVGRenderer<i_slint_renderer_femtovg::wgpu::WGPUBackend>,
    requested_graphics_api: Option<RequestedGraphicsAPI>,
    kept_device: Rc<KeptDeviceSlot>,
}

/// What a window last drew with, for its next native window.
#[cfg(feature = "renderer-femtovg-wgpu")]
type KeptDeviceSlot = std::cell::RefCell<Option<KeptDevice>>;

#[cfg(feature = "renderer-femtovg-wgpu")]
thread_local! {
    /// What the windows of this thread keep, for [`release_kept_devices`].
    static KEPT_DEVICES: std::cell::RefCell<Vec<std::rc::Weak<KeptDeviceSlot>>> =
        const { std::cell::RefCell::new(Vec::new()) };
}

/// Releases the devices that windows keep for their next native window. The event loop does
/// so as it ends, which leaves a hidden window with nothing of its graphics, as before it
/// kept a device. A device left to the cleanup at the exit of the process would be destroyed
/// after Windows ended every other thread, those of the graphics driver among them.
#[cfg(feature = "renderer-femtovg-wgpu")]
pub(crate) fn release_kept_devices() {
    KEPT_DEVICES.with_borrow_mut(|kept_devices| {
        // Probe only.
        let held = kept_devices
            .iter()
            .filter(|kept| kept.upgrade().is_some_and(|kept| kept.borrow().is_some()))
            .count();
        if !kept_devices.is_empty() {
            eprintln!("PROBE the event loop ended with {held} kept device(s)");
        }
        // Probe only: `0` leaves them to the exit of the process, to show what that does.
        if std::env::var_os("FLECTAR_PROBE_RELEASE").is_some_and(|release| release == "0") {
            return;
        }
        kept_devices.retain(|kept_device| {
            kept_device.upgrade().is_some_and(|kept_device| {
                kept_device.take();
                true
            })
        })
    });
}

/// A window whose native window is destroyed while it is hidden gives up its surface and
/// everything drawn for it, and is shown again in a new native window. It keeps its device
/// for that one: looking for an adapter and creating a device are most of the calls into the
/// graphics driver that a window needs.
#[cfg(feature = "renderer-femtovg-wgpu")]
#[derive(Clone)]
struct KeptDevice {
    instance: i_slint_core::graphics::wgpu_30::wgpu::Instance,
    adapter: i_slint_core::graphics::wgpu_30::wgpu::Adapter,
    device: i_slint_core::graphics::wgpu_30::wgpu::Device,
    queue: i_slint_core::graphics::wgpu_30::wgpu::Queue,
    /// Set by the device when it is lost. Nothing can be drawn with it then.
    lost: Arc<std::sync::atomic::AtomicBool>,
}

#[cfg(feature = "renderer-femtovg-wgpu")]
impl KeptDevice {
    fn is_lost(&self) -> bool {
        self.lost.load(std::sync::atomic::Ordering::Relaxed)
    }

    /// Whether `init`, asked to draw with this device, gave the window a surface to draw on.
    ///
    /// A device that was lost while nothing was drawn says so at its first call, and wgpu
    /// passes that on to nobody but the callback that sets `lost`. Any other error of the
    /// device would end the application, as nothing in the renderer catches it. It is caught
    /// here instead: a kept device that is of no use gives way to a new one.
    fn serves(
        &self,
        init: impl FnOnce(Option<RequestedGraphicsAPI>) -> Result<(), PlatformError>,
    ) -> bool {
        use i_slint_core::graphics::wgpu_30::{
            api::WGPUConfiguration, poll_once, wgpu::ErrorFilter,
        };
        if self.is_lost() {
            return false;
        }
        let validation = self.device.push_error_scope(ErrorFilter::Validation);
        let internal = self.device.push_error_scope(ErrorFilter::Internal);
        let out_of_memory = self.device.push_error_scope(ErrorFilter::OutOfMemory);
        let initialized = init(Some(RequestedGraphicsAPI::WGPU30(WGPUConfiguration::Manual {
            instance: self.instance.clone(),
            adapter: self.adapter.clone(),
            device: self.device.clone(),
            queue: self.queue.clone(),
        })));
        // Scopes end in the reverse of the order they began in.
        let caught = [out_of_memory, internal, validation]
            .map(|scope| !matches!(poll_once(scope.pop()), Some(None)));
        initialized.is_ok() && !caught.contains(&true) && !self.is_lost()
    }
}

#[cfg(feature = "renderer-femtovg-wgpu")]
impl WGPUFemtoVGRenderer {
    pub fn new_suspended(
        shared_backend_data: &Rc<crate::SharedBackendData>,
    ) -> Result<Box<dyn WinitCompatibleRenderer>, PlatformError> {
        if !i_slint_core::graphics::wgpu_30::any_wgpu30_adapters_with_gpu(
            shared_backend_data.requested_graphics_api.clone(),
            wgpu_backends_to_avoid(),
        ) {
            return Err(PlatformError::from("WGPU: No GPU adapters found"));
        }
        let kept_device = Rc::default();
        KEPT_DEVICES.with_borrow_mut(|kept_devices| {
            // The windows that are gone leave the list.
            kept_devices.retain(|kept_device| kept_device.strong_count() > 0);
            kept_devices.push(Rc::downgrade(&kept_device));
        });
        Ok(Box::new(Self {
            renderer: FemtoVGRenderer::<i_slint_renderer_femtovg::wgpu::WGPUBackend>::new_suspended(
            ),
            requested_graphics_api: shared_backend_data.requested_graphics_api.clone(),
            kept_device,
        }))
    }

    /// Keeps what the window draws with for its next native window. A device that the
    /// application brought is the application's to keep, and on the web the device is set
    /// up only after the window was resumed.
    fn keep_device(
        &self,
        instance: &i_slint_core::graphics::wgpu_30::wgpu::Instance,
        adapter: &i_slint_core::graphics::wgpu_30::wgpu::Adapter,
        device: &i_slint_core::graphics::wgpu_30::wgpu::Device,
        queue: &i_slint_core::graphics::wgpu_30::wgpu::Queue,
    ) {
        if cfg!(target_arch = "wasm32")
            || matches!(
                self.requested_graphics_api,
                Some(RequestedGraphicsAPI::WGPU30(
                    i_slint_core::graphics::wgpu_30::api::WGPUConfiguration::Manual { .. }
                ))
            )
        {
            return;
        }
        // Probe only: `none` keeps nothing, as before the patch.
        if std::env::var_os("FLECTAR_PROBE_KEEP").is_some_and(|keep| keep == "none") {
            return;
        }
        let mut kept_device = self.kept_device.borrow_mut();
        // Devices of different instances can compare equal.
        if kept_device
            .as_ref()
            .is_some_and(|kept| kept.instance == *instance && kept.device == *device)
        {
            return;
        }
        let lost = Arc::new(std::sync::atomic::AtomicBool::new(false));
        device.set_device_lost_callback({
            let lost = lost.clone();
            move |_, _| lost.store(true, std::sync::atomic::Ordering::Relaxed)
        });
        *kept_device = Some(KeptDevice {
            instance: instance.clone(),
            adapter: adapter.clone(),
            device: device.clone(),
            queue: queue.clone(),
            lost,
        });
    }
}

#[cfg(feature = "renderer-femtovg-wgpu")]
impl WinitCompatibleRenderer for WGPUFemtoVGRenderer {
    #[cfg(target_os = "macos")]
    fn set_transparent(&self, transparent: bool) -> Result<(), PlatformError> {
        self.renderer.set_transparent(transparent);
        Ok(())
    }

    fn render(&self, window: &i_slint_core::api::Window) -> Result<DrawOutcome, PlatformError> {
        // Use the Ext entry point so we get the `DrawOutcome` back without changing
        // `FemtoVGRenderer::render`'s public `Result<(), _>` signature.
        self.renderer.render_transformed(0., (0., 0.), window.size())
    }

    fn as_core_renderer(&self) -> &dyn Renderer {
        &self.renderer
    }

    fn suspend(&self) -> Result<(), PlatformError> {
        // Also releases the winit window the callback holds on to.
        self.renderer.set_pre_present_callback(None);
        self.renderer.clear_graphics_context()?;
        // Probe only: what the last frames drew with stays with the device until it is
        // polled. `0` leaves it, `wait` waits up to a second for the last frame.
        if let Some(kept) = &*self.kept_device.borrow() {
            use i_slint_core::graphics::wgpu_30::wgpu::PollType;
            let poll = match std::env::var("FLECTAR_PROBE_POLL").as_deref() {
                Ok("0") => None,
                Ok("wait") => Some(PollType::Wait {
                    submission_index: None,
                    timeout: Some(std::time::Duration::from_secs(1)),
                }),
                _ => Some(PollType::Poll),
            };
            if let Some(poll) = poll {
                let status = kept.device.poll(poll);
                if std::env::var_os("FLECTAR_PROBE_POLL_LOG").is_some() {
                    eprintln!("PROBE poll after hide: {status:?}");
                }
            }
        }
        Ok(())
    }

    #[cfg(target_os = "windows")]
    fn presentation_may_use_transparency(&self) -> bool {
        self.renderer.presentation_may_use_transparency()
    }

    fn resume(
        &self,
        active_event_loop: &ActiveEventLoop,
        window_attributes: winit::window::WindowAttributes,
        window_adapter_weak: std::rc::Weak<crate::winitwindowadapter::WinitWindowAdapter>,
    ) -> Result<Arc<winit::window::Window>, PlatformError> {
        let transparent = window_attributes.transparent;
        let winit_window = Arc::new(active_event_loop.create_window(window_attributes).map_err(
            |winit_os_error| {
                PlatformError::from(format!(
                    "Error creating native window for FemtoVG rendering: {}",
                    winit_os_error
                ))
            },
        )?);

        let context = {
            let window_adapter = window_adapter_weak.upgrade().ok_or_else(|| {
                PlatformError::from("Cannot initialize wgpu: window adapter is destroyed")
            })?;
            use i_slint_core::platform::WindowAdapter;
            i_slint_core::window::WindowInner::from_pub(window_adapter.window()).context().clone()
        };

        let init = |requested_graphics_api: Option<RequestedGraphicsAPI>| {
            let window_handle = Box::new(winit_window.clone())
                as Box<dyn i_slint_core::graphics::wgpu_30::wgpu::DisplayAndWindowHandle>;
            let window_adapter_weak = window_adapter_weak.clone();
            let winit_window_for_size = winit_window.clone();
            i_slint_core::graphics::wgpu_30::init_instance_adapter_device_queue_surface_then(
                &context,
                window_handle,
                requested_graphics_api,
                wgpu_backends_to_avoid(),
                move |instance, adapter, device, queue, surface| {
                    finalize_wgpu_init(
                        &window_adapter_weak,
                        &winit_window_for_size,
                        instance,
                        adapter,
                        device,
                        queue,
                        surface,
                        transparent,
                    )?;
                    #[cfg(target_arch = "wasm32")]
                    i_slint_core::debug_log!("Slint: Using FemtoVG WGPU renderer");
                    Ok(())
                },
            )
        };

        // A window that was hidden draws with the device it kept. One that is of no use any
        // more, or that cannot present to the new window, gives way to a new device, found
        // as the first one was.
        let kept = self.kept_device.borrow().clone();
        if !kept.is_some_and(|kept| kept.serves(&init)) {
            if self.kept_device.take().is_some() {
                i_slint_core::debug_log!(
                    "Slint: The window's WGPU device is of no use any more, looking for a new one"
                );
                self.renderer.clear_graphics_context()?;
            }
            init(self.requested_graphics_api.clone())?;
        }

        self.renderer.set_pre_present_callback(Some(Box::new({
            let winit_window = winit_window.clone();
            move || winit_window.pre_present_notify()
        })));

        Ok(winit_window)
    }
}

#[cfg(feature = "renderer-femtovg-wgpu")]
fn finalize_wgpu_init(
    window_adapter_weak: &std::rc::Weak<crate::winitwindowadapter::WinitWindowAdapter>,
    winit_window: &Arc<winit::window::Window>,
    instance: i_slint_core::graphics::wgpu_30::wgpu::Instance,
    adapter: i_slint_core::graphics::wgpu_30::wgpu::Adapter,
    device: i_slint_core::graphics::wgpu_30::wgpu::Device,
    queue: i_slint_core::graphics::wgpu_30::wgpu::Queue,
    surface: i_slint_core::graphics::wgpu_30::wgpu::Surface<'static>,
    transparent: bool,
) -> Result<(), PlatformError> {
    let Some(window_adapter) = window_adapter_weak.upgrade() else {
        return Ok(());
    };

    let this = (window_adapter.renderer() as &dyn std::any::Any)
        .downcast_ref::<WGPUFemtoVGRenderer>()
        .unwrap();

    // An adapter found for this window can present to it. One kept from the window before
    // is asked.
    if !adapter.is_surface_supported(&surface) {
        return Err(PlatformError::from("WGPU: The adapter cannot present to the window"));
    }
    this.keep_device(&instance, &adapter, &device, &queue);

    use crate::winit_compat::WindowSurfaceSizeExt;
    let slint_size =
        crate::winitwindowadapter::physical_size_to_slint(&winit_window.surface_size());
    this.renderer.configure_surface_from_init_result(
        instance,
        adapter,
        device,
        queue,
        surface,
        slint_size,
        transparent,
    );

    use i_slint_core::platform::WindowAdapter;
    window_adapter.request_redraw();
    Ok(())
}
