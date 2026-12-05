from pathlib import Path

Import("env")

framework = Path(env.PioPlatform().get_package_dir("framework-arduinoststm32"))
msc = framework / "system/Middlewares/ST/STM32_USB_Device_Library/Class/MSC"
env.Append(CPPPATH=[str(msc / "Inc")])
env.BuildSources(
    "$BUILD_DIR/usb_msc",
    str(msc / "Src"),
    src_filter=["+<usbd_msc*.c>", "-<usbd_msc_storage_template.c>"],
)
