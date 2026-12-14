/* 程序坞里的 Scrcpy-IOS 本体。启动的第一件事就是换成苹果图标。 */
#include <Python.h>
#import <Cocoa/Cocoa.h>

static void set_dock_icon(void) {
    @autoreleasepool {
        NSString *path = @"/Users/charliej/Applications/Scrcpy-IOS.app/Contents/Resources/AppIcon.png";
        NSImage *image = [[NSImage alloc] initWithContentsOfFile:path];
        if (image != nil) {
            [[NSApplication sharedApplication] setApplicationIconImage:image];
        }
    }
}

static const char *kBootstrap =
    "import sys\n"
    "sys.path.insert(0, '/Users/charliej/ios-mirror/.venv/lib/python3.12/site-packages')\n"
    "sys.argv = ['Scrcpy-IOS']\n"
    "import runpy\n"
    "runpy.run_path('/Users/charliej/ios-mirror/ios_mirror.py', run_name='__main__')\n";

int main(int argc, char **argv) {
    PyStatus status;
    PyConfig config;

    set_dock_icon();
    PyConfig_InitPythonConfig(&config);
    config.buffered_stdio = 0;
    status = PyConfig_SetBytesString(&config, &config.program_name, argc > 0 ? argv[0] : "Scrcpy-IOS");
    if (PyStatus_Exception(status)) {
        PyConfig_Clear(&config);
        return 1;
    }
    status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    if (PyStatus_Exception(status)) {
        Py_ExitStatusException(status);
    }
    int rc = PyRun_SimpleString(kBootstrap);
    int fin = Py_FinalizeEx();
    return (rc != 0 || fin < 0) ? 1 : 0;
}
