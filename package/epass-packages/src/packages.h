#pragma once
#include <errno.h>
#include <fcntl.h>
#include <jansson.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define RUN "/run/epass-packages"
#define CATALOG RUN "/catalog.json"
#define LIVE RUN "/live"
#define SNAPSHOT LIVE "/catalog.json"
#define BASE "/rom/usr/lib/epass"
#define BUILTINS "/rom/usr/share/epass/packages.json"
#define NAND "/overlay/packages"
#define SD "/sd/.epass/packages"
#define DEBUG "/usr/local/epass-debug"
#define STATE "/overlay/persist/packages"
#define QUEUE STATE "/jobs"
#define APK "/rom/usr/bin/apk"
#define PATHBUF 1024
#define ABI 1
#define EPASS_ARCH "riscv64"
#define EACH(a, i, x) json_array_foreach(a, i, x)

static inline const char *str(json_t *obj, const char *key)
{
    const char *s = json_string_value(json_object_get(obj, key));
    return s ? s : "";
}

static inline void put(json_t *obj, const char *key, const char *s)
{
    json_object_set_new(obj, key, json_string(s));
}

static inline bool yes(json_t *obj, const char *key)
{
    return json_is_true(json_object_get(obj, key));
}

int execute(char **out, const char *const argv[]);
#define run(out, ...) execute(out, (const char *const[]){__VA_ARGS__, NULL})
int mkdirs(const char *dir);
int atomic_json(const char *file, json_t *value, bool persistent);
json_t *read_json(const char *path);
bool valid_id(const char *id);
json_int_t mount_id(void);
bool in_use(const char *path);
bool valid_tree(const char *base);
int app_metadata(json_t *row, const char *path);
const char *device_platform(void);
bool valid_rom(json_t *rom);
bool compatible(json_t *spec);
int package_compatibility(json_t *row, json_t *info);
int package_record(json_t *row, const char *root, const char *sub, const char *id,
                   json_t *info, json_t *rom);
json_t *installed(const char *root, json_t *rom);
json_t *lookup(json_t *items, const char *id, const char *source);
void catalog_icons(json_t *items);
void prune_icons(json_t *items);
bool newer(const char *v, const char *old);
bool selected_override(json_t *row, json_t *builtin);
int set_override(json_t *row, json_t *builtin, bool enabled);
int refresh(void);
int refresh_candidate(const char *pending);
int manage(json_t *req, json_t *resp);

#define SD_QUEUE SD "/.jobs"
#define SD_LOCK "/var/run/sdmount.lock"
#define WORKDIR 192
bool job_id(const char *s);
bool boot_id(char boot[38]);
int free_space(const char *root, uint64_t bytes, bool sd);
int job_workspace(json_t *req, char work[WORKDIR]);
int prepare_job(json_t *req, json_t *resp);
int discard_job(json_t *req);
int clean_stage(json_t *req);
void recover_jobs(bool boot);
