/*
 * DecisionsAI in-bundle interpreter & Dock launcher.
 *
 * Homebrew/venv python re-execs Python.app, so Activity Monitor, Dock, and TCC
 * label the process "Python" with a Python icon. Running Python from this
 * Mach-O inside decisions.app/Contents/MacOS/DecisionsAI binds the process to
 * decisions.app/Contents/Info.plist and icon.icns.
 *
 * - Launched with no script args (e.g. Finder/Dock double-click, or only -psn_*):
 *   delegates to <project_root>/bin/dock-app-launcher.sh, which starts
 *   decisions-run.sh -> DecisionsAI bin/start.py.
 * - Launched with args (e.g. DecisionsAI bin/start.py, DecisionsAI -c ...):
 *   embeds libpython using the decisions virtualenv and runs Py_RunMain().
 */
#include <Python.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int path_is_dir(const char *path)
{
    struct stat st;
    return path && path[0] && stat(path, &st) == 0 && S_ISDIR(st.st_mode);
}

static int self_path(char *out, uint32_t cap)
{
    if (_NSGetExecutablePath(out, &cap) != 0) {
        return -1;
    }
    char real[PATH_MAX];
    if (realpath(out, real) != NULL) {
        strncpy(out, real, cap);
        out[cap - 1] = '\0';
    }
    return 0;
}

static void dirname_copy(const char *path, char *out, size_t n)
{
    char tmp[PATH_MAX];
    strncpy(tmp, path, sizeof tmp - 1);
    tmp[sizeof tmp - 1] = '\0';
    strncpy(out, dirname(tmp), n - 1);
    out[n - 1] = '\0';
}

static int venv_root(char *out, size_t n)
{
    const char *explicit = getenv("DECISIONS_PYTHON");
    if (explicit && explicit[0]) {
        char bin[PATH_MAX];
        dirname_copy(explicit, bin, sizeof bin);
        dirname_copy(bin, out, n);
        if (path_is_dir(out)) {
            return 0;
        }
    }
    const char *home = getenv("HOME");
    if (!home || !home[0]) {
        return -1;
    }
    snprintf(out, n, "%s/.virtualenvs/decisions", home);
    return path_is_dir(out) ? 0 : -1;
}

static int read_pyvenv(const char *venv, char *exec_line, size_t en, char *ver, size_t vn)
{
    char cfg[PATH_MAX];
    snprintf(cfg, sizeof cfg, "%s/pyvenv.cfg", venv);
    FILE *fp = fopen(cfg, "r");
    if (!fp) {
        return -1;
    }
    char line[PATH_MAX];
    exec_line[0] = '\0';
    ver[0] = '\0';
    while (fgets(line, sizeof line, fp)) {
        char *eq = strchr(line, '=');
        if (!eq) {
            continue;
        }
        *eq = '\0';
        char *key = line;
        char *val = eq + 1;
        while (*key == ' ' || *key == '\t') {
            key++;
        }
        char *key_end = key + strlen(key);
        while (key_end > key && (key_end[-1] == ' ' || key_end[-1] == '\t')) {
            *--key_end = '\0';
        }
        while (*val == ' ' || *val == '\t') {
            val++;
        }
        char *nl = strchr(val, '\n');
        if (nl) {
            *nl = '\0';
        }
        if (strcmp(key, "executable") == 0) {
            strncpy(exec_line, val, en - 1);
            exec_line[en - 1] = '\0';
        } else if (strcmp(key, "version") == 0 && !ver[0]) {
            strncpy(ver, val, vn - 1);
            ver[vn - 1] = '\0';
        }
    }
    fclose(fp);
    if (ver[0]) {
        char *dot = strchr(ver, '.');
        if (dot) {
            dot = strchr(dot + 1, '.');
            if (dot) {
                *dot = '\0';
            }
        }
    }
    return exec_line[0] ? 0 : -1;
}

static int python_home_from_venv(const char *venv, char *out, size_t n, char *ver, size_t vn)
{
    char executable[PATH_MAX];
    if (read_pyvenv(venv, executable, sizeof executable, ver, vn) == 0) {
        char bin[PATH_MAX], version_dir[PATH_MAX];
        dirname_copy(executable, bin, sizeof bin);
        dirname_copy(bin, version_dir, sizeof version_dir);
        if (path_is_dir(version_dir)) {
            strncpy(out, version_dir, n - 1);
            out[n - 1] = '\0';
            return 0;
        }
    }
    return -1;
}

static int add_site_packages(const char *venv, const char *ver)
{
    char sitepkg[PATH_MAX];
    snprintf(sitepkg, sizeof sitepkg, "%s/lib/python%s/site-packages", venv, ver[0] ? ver : "3.12");
    PyObject *site = PyImport_ImportModule("site");
    if (!site) {
        return -1;
    }
    PyObject *result = PyObject_CallMethod(site, "addsitedir", "s", sitepkg);
    Py_DECREF(site);
    if (!result) {
        return -1;
    }
    Py_DECREF(result);
    return 0;
}

static int is_dock_launch_args(int argc, char **argv)
{
    if (argc <= 1) {
        return 1;
    }
    for (int i = 1; i < argc; i++) {
        if (strncmp(argv[i], "-psn_", 5) != 0) {
            return 0;
        }
    }
    return 1;
}

static int exec_dock_launcher(const char *exe)
{
    char macos_dir[PATH_MAX];
    char contents_dir[PATH_MAX];
    char app_dir[PATH_MAX];
    char project_root[PATH_MAX];
    char launcher[PATH_MAX];

    dirname_copy(exe, macos_dir, sizeof macos_dir);
    dirname_copy(macos_dir, contents_dir, sizeof contents_dir);
    dirname_copy(contents_dir, app_dir, sizeof app_dir);
    dirname_copy(app_dir, project_root, sizeof project_root);

    snprintf(launcher, sizeof launcher, "%s/bin/dock-app-launcher.sh", project_root);
    setenv("DECISIONS_DOCK_APP", "1", 1);
    setenv("DECISIONS_APP_BUNDLE", app_dir, 1);
    setenv("DECISIONS_PROJECT_ROOT", project_root, 1);

    char *const bash_argv[] = {"/bin/bash", launcher, NULL};
    execv("/bin/bash", bash_argv);
    perror("DecisionsAI: execv dock-app-launcher.sh failed");
    return 1;
}

int main(int argc, char **argv)
{
    char exe[PATH_MAX];
    if (self_path(exe, sizeof exe) != 0) {
        fprintf(stderr, "DecisionsAI: cannot resolve executable path\n");
        return 1;
    }

    if (is_dock_launch_args(argc, argv)) {
        return exec_dock_launcher(exe);
    }

    char venv[PATH_MAX];
    if (venv_root(venv, sizeof venv) != 0) {
        fprintf(stderr, "DecisionsAI: venv not found (set DECISIONS_PYTHON)\n");
        return 1;
    }
    setenv("VIRTUAL_ENV", venv, 0);

    char home[PATH_MAX];
    char ver[16];
    if (python_home_from_venv(venv, home, sizeof home, ver, sizeof ver) != 0) {
        fprintf(stderr, "DecisionsAI: cannot read %s/pyvenv.cfg\n", venv);
        return 1;
    }

    /* Strip any macOS LaunchServices -psn_* arguments before passing to Python. */
    char **clean_argv = calloc((size_t)argc + 1, sizeof(char *));
    if (!clean_argv) {
        fprintf(stderr, "DecisionsAI: out of memory\n");
        return 1;
    }
    int clean_argc = 0;
    clean_argv[clean_argc++] = argv[0];
    for (int i = 1; i < argc; i++) {
        if (strncmp(argv[i], "-psn_", 5) != 0) {
            clean_argv[clean_argc++] = argv[i];
        }
    }

    PyStatus status;
    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    status = PyConfig_SetBytesString(&config, &config.executable, exe);
    if (PyStatus_Exception(status)) {
        goto fail;
    }
    status = PyConfig_SetBytesString(&config, &config.home, home);
    if (PyStatus_Exception(status)) {
        goto fail;
    }
    status = PyConfig_SetBytesString(&config, &config.prefix, venv);
    if (PyStatus_Exception(status)) {
        goto fail;
    }
    status = PyConfig_SetBytesString(&config, &config.exec_prefix, venv);
    if (PyStatus_Exception(status)) {
        goto fail;
    }
    status = PyConfig_SetBytesString(&config, &config.base_prefix, home);
    if (PyStatus_Exception(status)) {
        goto fail;
    }
    status = PyConfig_SetBytesString(&config, &config.base_exec_prefix, home);
    if (PyStatus_Exception(status)) {
        goto fail;
    }
    status = PyConfig_SetBytesArgv(&config, clean_argc, clean_argv);
    if (PyStatus_Exception(status)) {
        goto fail;
    }

    status = Py_InitializeFromConfig(&config);
    PyConfig_Clear(&config);
    free(clean_argv);
    clean_argv = NULL;
    if (PyStatus_Exception(status)) {
        Py_ExitStatusException(status);
    }

    if (add_site_packages(venv, ver) != 0) {
        PyErr_Print();
        return 1;
    }
    return Py_RunMain();

fail:
    PyConfig_Clear(&config);
    free(clean_argv);
    Py_ExitStatusException(status);
    return 1;
}
