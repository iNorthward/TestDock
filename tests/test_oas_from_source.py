"""scripts/oas_from_source.py：只用合成的 Java 片段，不读取任何真实源项目。"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

import _platform_paths  # noqa: F401
import candidate_profile
import candidate_rules as rules
import gen_d_series_candidates as gen_d
import gen_e_series_candidates as gen_e
import gen_f_series_candidates as gen_f
import gen_r_series_candidates as gen_r
import oas_from_source as tool
from candidate_inputs import iter_openapi_operations, load_openapi_snapshot
from openapi_contract import UNRESOLVED, resolve_schema, schema_issues

IMPORTS = """
import java.math.BigDecimal;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.util.*;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import javax.validation.Valid;
import javax.validation.constraints.*;
import io.swagger.v3.oas.annotations.media.Schema;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.validation.annotation.Validated;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.multipart.MultipartFile;
"""

ENVELOPE = """
public class Reply<T> {
    private boolean success;
    private int code;
    private String msg;
    private T data;
}
"""

PAGE = """
public class Paged<T> {
    private List<T> records;
    private long total;
}
"""


def java(body: str, package: str = "demo") -> str:
    return f"package {package};\n{IMPORTS}\n{textwrap.dedent(body)}"


def controller(methods: str, *, head: str = '@RestController\n@RequestMapping("/items")', name: str = "ItemApi") -> str:
    return java(f"{head}\npublic class {name} {{\n{textwrap.dedent(methods)}\n}}\n")


class SourceCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "src-root"
        self.stubs = Path(self._tmp.name) / "stubs"
        self.out = Path(self._tmp.name) / "pack" / "contracts" / "openapi.static.json"

    def write(self, files: dict, base: Path | None = None) -> None:
        for name, source in files.items():
            path = (base or self.root) / "src/main/java/demo" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")

    def build(self, files: dict, *, stubs: dict | None = None, prefix: str = "") -> dict:
        self.write(files)
        if stubs:
            self.write(stubs, self.stubs)
        return tool.build_document([self.root], [self.stubs] if stubs else [], prefix)

    def operation(self, document: dict, method: str, path: str) -> dict:
        return document["paths"][path][method]

    def schema(self, document: dict, name: str) -> dict:
        return document["components"]["schemas"][name]

    def params(self, operation: dict) -> dict:
        return {(item["in"], item["name"]): item for item in operation["parameters"]}


class RoutingTests(SourceCase):
    def test_class_prefix_method_paths_and_explicit_gateway_prefix(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @GetMapping("/page")
                    public Reply<String> page() { return null; }
                    @PostMapping({"/save", "create"})
                    public Reply<String> save() { return null; }
                    @RequestMapping(value = "/{id:\\\\d+}", method = {RequestMethod.PUT, RequestMethod.DELETE})
                    public Reply<String> change(@PathVariable Long id) { return null; }
                    @DeleteMapping
                    public Reply<String> clear() { return null; }
                    """
                ),
                "Reply.java": java(ENVELOPE),
            },
            prefix="/svc/",
        )
        self.assertEqual(
            {path: sorted(item) for path, item in document["paths"].items()},
            {
                "/svc/items": ["delete"],
                "/svc/items/create": ["post"],
                "/svc/items/page": ["get"],
                "/svc/items/save": ["post"],
                "/svc/items/{id}": ["delete", "put"],
            },
        )
        self.assertEqual(document[tool.CONTRACT_SOURCE]["pathPrefix"], "/svc")
        self.assertEqual(self.operation(document, "get", "/svc/items/page")["x-platform-handler"], "ItemApi#page")

    def test_without_prefix_paths_are_controller_paths_only(self):
        document = self.build(
            {"ItemApi.java": controller('@GetMapping("list") public List<String> list() { return null; }')}
        )
        self.assertEqual(list(document["paths"]), ["/items/list"])
        self.assertEqual(document[tool.CONTRACT_SOURCE]["pathPrefix"], "")

    def test_path_prefix_must_be_a_fixed_absolute_prefix(self):
        self.write({"ItemApi.java": controller('@GetMapping("/a") public List<String> a() { return null; }')})
        for bad in ("svc", "/svc/{tenant}", "/a b"):
            with self.subTest(prefix=bad), self.assertRaises(ValueError):
                tool.build_document([self.root], [], bad)

    def test_string_constants_are_evaluated_and_unknown_ones_skip_the_handler(self):
        document = self.build(
            {
                "Routes.java": java(
                    'public interface Routes { String BASE = "/api"; String ITEMS = BASE + "/items"; }'
                ),
                "ItemApi.java": controller(
                    """
                    @GetMapping(Routes.ITEMS + "/all")
                    public List<String> all() { return null; }
                    @GetMapping(External.PATH)
                    public List<String> unknown() { return null; }
                    @GetMapping("/files/**")
                    public List<String> wildcard() { return null; }
                    @GetMapping("${app.path}/x")
                    public List<String> placeholder() { return null; }
                    @RequestMapping("/any")
                    public List<String> anyMethod() { return null; }
                    @GetMapping("/all2")
                    public List<String> first() { return null; }
                    """,
                    head="@RestController",
                ),
            }
        )
        self.assertEqual(sorted(document["paths"]), ["/all2", "/api/items/all"])
        skipped = {item["handler"]: item["reason"] for item in document[tool.SOURCE_REPORT]["skippedHandlers"]}
        self.assertEqual(
            set(skipped),
            {"ItemApi#unknown", "ItemApi#wildcard", "ItemApi#placeholder", "ItemApi#anyMethod"},
        )
        self.assertIn("HTTP method", skipped["ItemApi#anyMethod"])
        # 缺的常量类写进跳过原因，并计入「不在源码根内的类型」，接入者知道该补哪个桩类
        self.assertIn("常量类 External 不在源码根内", skipped["ItemApi#unknown"])
        self.assertEqual(document[tool.SOURCE_REPORT]["unresolvedTypes"], [{"name": "External", "count": 1}])

    def test_missing_or_ambiguous_constant_classes_are_named_in_the_report(self):
        document = self.build(
            {
                "AApi.java": java(
                    """
                    import static vendor.lib.Paths.REMOTE;

                    @RestController
                    @RequestMapping(AppConstant.PREFIX + "/a")
                    public class AApi {
                        @GetMapping("/one") public List<String> one() { return null; }
                        @GetMapping("/two") public List<String> two() { return null; }
                    }
                    """
                ),
                "BApi.java": controller(
                    """
                    @GetMapping(REMOTE) public List<String> imported() { return null; }
                    @GetMapping(Twice.PATH) public List<String> twice() { return null; }
                    @GetMapping(Known.MISSING) public List<String> member() { return null; }
                    @GetMapping("/ok") public List<String> ok() { return null; }
                    """,
                    head='import static vendor.lib.Paths.REMOTE;\n@RestController\n@RequestMapping("/b")',
                    name="BApi",
                ),
                "Known.java": java('public final class Known { public static final String PATH = "/k"; }'),
                "Twice.java": java('public final class Twice { public static final String PATH = "/t"; }'),
                "copy/Twice.java": java('public final class Twice { public static final String PATH = "/t2"; }'),
            }
        )
        self.assertEqual(list(document["paths"]), ["/b/ok"])
        skipped = {item["handler"]: item["reason"] for item in document[tool.SOURCE_REPORT]["skippedHandlers"]}
        for handler in ("AApi#one", "AApi#two"):
            self.assertEqual(skipped[handler], "类级路径不是可求值的字符串常量：常量类 AppConstant 不在源码根内")
        self.assertIn("常量类 Paths 不在源码根内", skipped["BApi#imported"])
        self.assertIn("Twice 在源码根内有 2 处同名定义", skipped["BApi#twice"])
        self.assertIn("常量 Known.MISSING 没有找到定义", skipped["BApi#member"])
        missing = {item["name"]: item["count"] for item in document[tool.SOURCE_REPORT]["unresolvedTypes"]}
        self.assertEqual(missing, {"AppConstant": 2, "Paths": 1})

    def test_operations_declared_by_more_than_one_handler_are_not_guessed(self):
        document = self.build(
            {
                "AlphaApi.java": controller(
                    """
                    @GetMapping("/{id}") public Item one(@PathVariable Long id) { return null; }
                    @PostMapping("/same") public Item first(@RequestBody Item item) { return null; }
                    @PostMapping("/same") public Item second(@RequestParam String name) { return null; }
                    """,
                    head='@RestController\n@RequestMapping({"/dup", "/dup/"})',
                    name="AlphaApi",
                ),
                "BetaApi.java": controller(
                    '@GetMapping("/dup/{code}") public List<String> other(@PathVariable String code) { return null; }',
                    head="@RestController",
                    name="BetaApi",
                ),
                "GammaApi.java": controller(
                    '@GetMapping("/{key}") public String third(@PathVariable String key) { return null; }',
                    head='@RestController\n@RequestMapping("/dup")',
                    name="GammaApi",
                ),
                "Item.java": java("public class Item { private Long id; }"),
            }
        )
        # 路径变量名不同但模板相同的两条声明不算冲突（OAS 路径不同）；完全相同的才算
        self.assertEqual(sorted(document["paths"]), ["/dup/same", "/dup/{code}", "/dup/{id}", "/dup/{key}"])
        same = self.operation(document, "post", "/dup/same")
        self.assertEqual(same[tool.CONFLICTING_HANDLERS], ["AlphaApi#first", "AlphaApi#second"])
        self.assertEqual(same["parameters"], [])
        self.assertNotIn("requestBody", same)
        self.assertIn("同时声明", same["responses"]["200"][UNRESOLVED])
        self.assertIn("同时声明", same[tool.UNRESOLVED_INPUTS][0])
        self.assertEqual(rules.walk_response(same, rules.build_profile())["kind"], "unresolved")
        report = document[tool.SOURCE_REPORT]
        self.assertEqual(
            report["conflictingOperations"],
            [{"operation": "POST /dup/same", "handlers": ["AlphaApi#first", "AlphaApi#second"]}],
        )
        self.assertEqual(report["skippedHandlers"], [])
        # 同一个处理方法经两个等价的类级路径得到同一条接口，不是冲突
        self.assertNotIn(tool.CONFLICTING_HANDLERS, self.operation(document, "get", "/dup/{id}"))

    def test_three_controllers_on_one_operation_list_every_source(self):
        files = {
            f"{name}.java": controller(
                f'@GetMapping("/ping") public List<String> ping{name}() {{ return null; }}',
                head='@RestController\n@RequestMapping("/shared")',
                name=name,
            )
            for name in ("OneApi", "TwoApi", "ThreeApi")
        }
        document = self.build(files)
        handlers = self.operation(document, "get", "/shared/ping")[tool.CONFLICTING_HANDLERS]
        self.assertEqual(sorted(handlers), ["OneApi#pingOneApi", "ThreeApi#pingThreeApi", "TwoApi#pingTwoApi"])
        self.assertEqual(document[tool.SOURCE_REPORT]["operations"], 1)

    def test_constants_inherited_from_implemented_interfaces_are_visible(self):
        document = self.build(
            {
                "RemoteApi.java": java(
                    'public interface RemoteApi { String PREFIX = "/inner"; String PING = PREFIX + "/ping"; }'
                ),
                "ItemApi.java": java(
                    """
                    @RestController
                    public class ItemApi implements RemoteApi {
                        @GetMapping(PING)
                        public List<String> ping() { return null; }
                    }
                    """
                ),
            }
        )
        self.assertEqual(list(document["paths"]), ["/inner/ping"])

    def test_only_rest_handlers_become_operations(self):
        document = self.build(
            {
                "ItemApi.java": controller('@GetMapping("/a") public List<String> a() { return null; }'),
                "PageController.java": controller(
                    """
                    @GetMapping("/view")
                    public String view() { return "index"; }
                    @ResponseBody @GetMapping("/data")
                    public List<String> data() { return null; }
                    """,
                    head='@Controller\n@RequestMapping("/pages")',
                    name="PageController",
                ),
                "Client.java": java('public interface Client { @GetMapping("/remote") List<String> remote(); }'),
                "Helper.java": java(
                    'public class Helper { @GetMapping("/orphan") public List<String> orphan() { return null; } }'
                ),
            }
        )
        self.assertEqual(sorted(document["paths"]), ["/items/a", "/pages/data"])
        notes = document[tool.SOURCE_REPORT]["notes"]
        self.assertEqual(len(notes), 1)
        self.assertIn("Helper 带映射注解但不是控制器", notes[0])

    def test_mappings_declared_on_an_implemented_interface_are_used(self):
        document = self.build(
            {
                "RemoteApi.java": java(
                    """
                    public interface RemoteApi<T> {
                        String PREFIX = "/inner";
                        @PostMapping(PREFIX + "/find")
                        Reply<T> find(@RequestParam("code") String code, @RequestBody T probe);
                        @GetMapping(PREFIX + "/own")
                        Reply<T> own(Long id);
                    }
                    """
                ),
                "RemoteImpl.java": java(
                    """
                    @RestController
                    public class RemoteImpl implements RemoteApi<Item> {
                        @Override
                        public Reply<Item> find(String code, Item probe) { return null; }
                        @Override
                        @GetMapping("/override")
                        public Reply<Item> own(@RequestParam("itemId") Long id) { return null; }
                        public Reply<Item> helper(String unused) { return null; }
                    }
                    """
                ),
                "Item.java": java("public class Item { private String name; }"),
                "Reply.java": java(ENVELOPE),
            }
        )
        self.assertEqual(sorted(document["paths"]), ["/inner/find", "/override"])
        find = self.operation(document, "post", "/inner/find")
        self.assertEqual(find["x-platform-handler"], "RemoteImpl#find")
        self.assertEqual(list(self.params(find)), [("query", "code")])
        self.assertEqual(
            find["requestBody"]["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/Item"}
        )
        self.assertEqual(list(self.params(self.operation(document, "get", "/override"))), [("query", "itemId")])
        self.assertEqual(document[tool.SOURCE_REPORT]["notes"], [])

    def test_composed_controller_annotation_and_inherited_generic_handlers(self):
        document = self.build(
            {
                "Api.java": java("@RestController\npublic @interface Api {}"),
                "Crud.java": java(
                    """
                    public abstract class Crud<T> {
                        @GetMapping("/{id}")
                        public Reply<T> get(@PathVariable Long id) { return null; }
                        @PostMapping
                        public Reply<Long> add(@RequestBody T body) { return null; }
                    }
                    """
                ),
                "Item.java": java("public class Item { private String name; }"),
                "ItemApi.java": java(
                    """
                    @Api
                    @RequestMapping("/items")
                    public class ItemApi extends Crud<Item> {
                        @Override
                        @PostMapping("/add")
                        public Reply<Long> add(@RequestBody Item body) { return null; }
                    }
                    """
                ),
                "Reply.java": java(ENVELOPE),
            }
        )
        self.assertEqual(sorted(document["paths"]), ["/items/add", "/items/{id}"])
        response = self.operation(document, "get", "/items/{id}")["responses"]["200"]
        resolved = resolve_schema(response["content"]["application/json"]["schema"], document)
        self.assertEqual(resolved["properties"]["data"]["properties"], {"name": {"type": "string"}})
        self.assertEqual(document[tool.SOURCE_REPORT]["notes"], [])

    def test_test_sources_and_build_outputs_are_not_read(self):
        self.write({"ItemApi.java": controller('@GetMapping("/a") public List<String> a() { return null; }')})
        for folder in ("src/test/java/demo", "target/generated/demo"):
            path = self.root / folder / "Extra.java"
            path.parent.mkdir(parents=True)
            path.write_text(controller('@GetMapping("/x") public List<String> x() { return null; }', name="Extra"))
        document = tool.build_document([self.root])
        self.assertEqual(list(document["paths"]), ["/items/a"])
        self.assertEqual(document[tool.SOURCE_REPORT]["sourceFiles"], 1)


class SourceReadingTests(SourceCase):
    GBK_API = controller(
        """
        @Operation(summary = "按代理查詢", description = "淺色回调")
        @GetMapping("/agent")
        public List<String> agent(@Parameter(description = "代理淺") @RequestParam(value = "agentNo") String agentNo) { return null; }
        """
    )

    def raw(self, name: str, data: bytes) -> None:
        path = self.root / "src/main/java/demo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def test_non_utf8_source_is_decoded_with_its_real_encoding_and_reported(self):
        encoded = self.GBK_API.encode("gbk")
        self.assertIn(b"\x9c\\", encoded)  # 「淺」的 GBK 尾字节是反斜杠：按 UTF-8 加替换字符读会让转义错位
        with self.assertRaises(UnicodeDecodeError):
            encoded.decode("utf-8")
        self.raw("ItemApi.java", encoded)
        self.raw("Bom.java", b"\xef\xbb\xbf" + java("public class Bom { private String a; }").encode("utf-8"))
        document = tool.build_document([self.root])
        operation = self.operation(document, "get", "/items/agent")
        param = self.params(operation)[("query", "agentNo")]
        self.assertTrue(param["required"])
        self.assertEqual(param["description"], "代理淺")
        self.assertEqual(operation["summary"], "按代理查詢")
        self.assertEqual(operation["description"], "淺色回调")
        self.assertNotIn("\ufffd", json.dumps(document, ensure_ascii=False))
        report = document[tool.SOURCE_REPORT]
        self.assertEqual(report["nonUtf8Files"], [{"file": "src/main/java/demo/ItemApi.java", "encoding": "gb18030"}])
        self.assertEqual(report["skippedFiles"], [])
        self.assertEqual(report["sourceFiles"], 2)

    def test_undecodable_source_is_skipped_and_listed_instead_of_parsed_with_replacements(self):
        self.write({"ItemApi.java": controller('@GetMapping("/a") public List<String> a() { return null; }')})
        broken = controller('@GetMapping("/broken") public List<String> b() { return null; }', name="Broken")
        self.raw("Broken.java", broken.encode("utf-8") + b"// \xff\xff\n")
        document = tool.build_document([self.root])
        self.assertEqual(list(document["paths"]), ["/items/a"])
        report = document[tool.SOURCE_REPORT]
        self.assertEqual([item["file"] for item in report["skippedFiles"]], ["src/main/java/demo/Broken.java"])
        self.assertIn("无法可靠解码", report["skippedFiles"][0]["reason"])
        self.assertEqual(report["sourceFiles"], 1)
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            tool._print_report(document, None)
        self.assertIn("Broken.java", stream.getvalue())

    def test_symbolic_links_are_never_followed_and_are_listed(self):
        outside = Path(self._tmp.name) / "outside"
        (outside / "pkg").mkdir(parents=True)
        leaked = controller('@GetMapping("/leak") public List<String> leak() { return null; }', name="LeakApi")
        (outside / "LeakApi.java").write_text(leaked, encoding="utf-8")
        (outside / "pkg" / "DirApi.java").write_text(leaked.replace("LeakApi", "DirApi").replace("/leak", "/dir"))
        self.write({"ItemApi.java": controller('@GetMapping("/a") public List<String> a() { return null; }')})
        base = self.root / "src/main/java/demo"
        try:
            (base / "LeakApi.java").symlink_to(outside / "LeakApi.java")
            (base / "linked").symlink_to(outside / "pkg", target_is_directory=True)
            (base / "Alias.java").symlink_to(base / "ItemApi.java")
        except OSError as exc:  # pragma: no cover - 文件系统不支持符号链接
            self.skipTest(f"无法创建符号链接: {exc}")
        document = tool.build_document([self.root])
        self.assertEqual(list(document["paths"]), ["/items/a"])
        report = document[tool.SOURCE_REPORT]
        self.assertEqual(report["sourceFiles"], 1)
        self.assertEqual(
            sorted(item["file"] for item in report["skippedFiles"]),
            ["src/main/java/demo/Alias.java", "src/main/java/demo/LeakApi.java", "src/main/java/demo/linked/"],
        )
        self.assertTrue(all("符号链接" in item["reason"] for item in report["skippedFiles"]))
        # 源码根嵌套时同一个链接只列一次
        nested = tool.build_document([self.root, self.root / "src/main/java"])
        self.assertEqual(len(nested[tool.SOURCE_REPORT]["skippedFiles"]), 3)

    def test_nested_or_repeated_roots_read_each_file_once(self):
        self.write(
            {
                "ItemApi.java": controller(
                    '@GetMapping("/a") public List<String> a() { return null; }',
                    head="@RestController\n@RequestMapping(Routes.ITEMS)",
                ),
                "common/Routes.java": java(
                    'public final class Routes { public static final String ITEMS = "/items"; }', package="demo"
                ),
            }
        )
        nested = self.root / "src/main/java/demo/common"
        alone = tool.build_document([self.root])
        for roots, stubs in (([self.root, nested], []), ([self.root, self.root], []), ([self.root], [nested])):
            with self.subTest(roots=len(roots), stubs=len(stubs)):
                document = tool.build_document(roots, stubs)
                self.assertEqual(document, alone)
        self.assertEqual(list(alone["paths"]), ["/items/a"])
        self.assertEqual(alone[tool.SOURCE_REPORT]["sourceFiles"], 2)
        self.assertEqual(alone[tool.SOURCE_REPORT]["skippedHandlers"], [])


class ParameterTests(SourceCase):
    def test_path_query_header_and_body_bindings(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @PostMapping("/{id}/tags")
                    public Reply<String> tag(
                            @PathVariable("id") Long itemId,
                            @RequestParam String name,
                            @RequestParam(value = "page_no", defaultValue = "1") Integer pageNo,
                            @RequestParam(name = "keyword", required = false) String kw,
                            @RequestParam Optional<Boolean> active,
                            @RequestHeader("X-Trace") String trace,
                            @CookieValue(value = "sid", required = false) String sid,
                            @RequestBody(required = false) Tag body,
                            HttpServletRequest request) { return null; }
                    """
                ),
                "Tag.java": java("public class Tag { private String label; }"),
                "Reply.java": java(ENVELOPE),
            }
        )
        operation = self.operation(document, "post", "/items/{id}/tags")
        params = self.params(operation)
        self.assertEqual(
            {key: item["required"] for key, item in params.items()},
            {
                ("path", "id"): True,
                ("query", "name"): True,
                ("query", "page_no"): False,
                ("query", "keyword"): False,
                ("query", "active"): False,
                ("header", "X-Trace"): True,
                ("cookie", "sid"): False,
            },
        )
        self.assertEqual(params[("path", "id")]["schema"], {"type": "integer", "format": "int64"})
        self.assertEqual(params[("query", "page_no")]["schema"], {"type": "integer", "format": "int32", "default": 1})
        self.assertEqual(params[("query", "active")]["schema"], {"type": "boolean"})
        body = operation["requestBody"]
        self.assertFalse(body["required"])
        self.assertEqual(body["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/Tag"})
        self.assertNotIn(tool.UNRESOLVED_INPUTS, operation)

    def test_unannotated_object_parameter_expands_to_query_parameters(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @GetMapping("/page")
                    public Reply<String> page(ItemQuery query, Long tenantId, State state) { return null; }
                    """
                ),
                "PageQuery.java": java("public class PageQuery { private Integer current = 1; private Integer size; }"),
                "State.java": java("public enum State { ON, OFF }"),
                "ItemQuery.java": java(
                    """
                    public class ItemQuery extends PageQuery {
                        private static final long serialVersionUID = 1L;
                        @Schema(description = "名称关键字")
                        private String keyword;
                        private State state;
                        private List<Long> ids;
                        private LocalDate startDate, endDate;
                        private Range range;
                        private Map<String, String> extra;
                        public static class Range { private int low; }
                    }
                    """
                ),
                "Reply.java": java(ENVELOPE),
            }
        )
        operation = self.operation(document, "get", "/items/page")
        params = self.params(operation)
        self.assertEqual(
            [name for _, name in params],
            ["current", "size", "keyword", "state", "ids", "startDate", "endDate", "tenantId"],
        )
        self.assertTrue(all(location == "query" and not item["required"] for (location, _), item in params.items()))
        self.assertEqual(params[("query", "keyword")]["description"], "名称关键字")
        self.assertEqual(params[("query", "state")]["schema"], {"type": "string", "enum": ["ON", "OFF"]})
        self.assertEqual(params[("query", "ids")]["schema"]["items"], {"type": "integer", "format": "int64"})
        self.assertEqual(params[("query", "endDate")]["schema"], {"type": "string", "format": "date"})
        notes = operation[tool.UNRESOLVED_INPUTS]
        self.assertEqual(len(notes), 2)
        self.assertTrue(any("query.range" in note for note in notes) and any("query.extra" in note for note in notes))

    def test_inputs_that_cannot_be_bound_statically_are_reported_not_guessed(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @GetMapping("/{id}/x")
                    public List<String> x(
                            @LoginUser Account account,
                            @RequestParam Map<String, String> all,
                            Outside outside,
                            @RequestAttribute("uid") Long uid) { return null; }
                    """
                )
            }
        )
        operation = self.operation(document, "get", "/items/{id}/x")
        self.assertEqual(operation["parameters"], [])
        notes = " | ".join(operation[tool.UNRESOLVED_INPUTS])
        for expected in ("@LoginUser", "Map", "Outside 不在源码根内", "路径变量 id"):
            self.assertIn(expected, notes)

    def test_operation_summary_and_description_come_from_the_documentation_annotations(self):
        document = self.build(
            {
                "Docs.java": java(
                    'public interface Docs { String PREFIX = "物品"; String LONG = PREFIX + "：按条件" + "分页查询"; }'
                ),
                "ItemApi.java": controller(
                    """
                    @Operation(summary = "列表", description = "返回全部物品")
                    @GetMapping("/a") public List<String> a() { return null; }
                    @ApiOperation(value = "旧式标题", notes = "旧式说明")
                    @GetMapping("/b") public List<String> b() { return null; }
                    @Operation(description = "只有说明")
                    @GetMapping("/c") public List<String> c() { return null; }
                    @GetMapping("/d") public List<String> d() { return null; }
                    @Operation(summary = Docs.PREFIX + "列表", description = Docs.LONG)
                    @GetMapping("/e") public List<String> e() { return null; }
                    @Operation(summary = "保留", description = Outside.TEXT)
                    @GetMapping("/f") public List<String> f() { return null; }
                    @Operation(summary = "", description = "  ")
                    @GetMapping("/g") public List<String> g() { return null; }
                    @Operation(summary = "新注解优先")
                    @ApiOperation(value = "旧标题", notes = "新注解没写说明时取旧注解")
                    @GetMapping("/h") public List<String> h() { return null; }
                    @ApiOperation(value = Docs.MISSING, notes = build())
                    @GetMapping("/i") public List<String> i() { return null; }
                    """
                ),
            }
        )

        def texts(path):
            operation = self.operation(document, "get", "/items/" + path)
            return {key: operation[key] for key in ("summary", "description") if key in operation}

        self.assertEqual(texts("a"), {"summary": "列表", "description": "返回全部物品"})
        self.assertEqual(texts("b"), {"summary": "旧式标题", "description": "旧式说明"})
        self.assertEqual(texts("c"), {"description": "只有说明"})
        self.assertEqual(texts("d"), {})
        self.assertEqual(texts("e"), {"summary": "物品列表", "description": "物品：按条件分页查询"})
        self.assertEqual(texts("f"), {"summary": "保留"})  # 求不出值的说明不写，也不编
        self.assertEqual(texts("g"), {})
        self.assertEqual(texts("h"), {"summary": "新注解优先", "description": "新注解没写说明时取旧注解"})
        self.assertEqual(texts("i"), {})
        report = document[tool.SOURCE_REPORT]
        self.assertEqual(
            report["notes"],
            [
                "ItemApi#f 的 @Operation.description 不是可求值的字符串常量，未写入：常量类 Outside 不在源码根内",
                "ItemApi#i 的 @ApiOperation.value 不是可求值的字符串常量，未写入：常量 Docs.MISSING 没有找到定义",
                "ItemApi#i 的 @ApiOperation.notes 不是可求值的字符串常量，未写入",
            ],
        )
        self.assertEqual(report["unresolvedTypes"], [{"name": "Outside", "count": 1}])
        # 说明写在 operation 上，不影响参数与响应
        self.assertEqual(self.operation(document, "get", "/items/a")["parameters"], [])

    def test_string_request_body_is_plain_text_unless_consumes_says_otherwise(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @PostMapping("/raw") public List<String> raw(@RequestBody String payload) { return null; }
                    @PostMapping(value = "/xml", consumes = "application/xml") public List<String> xml(@RequestBody String payload) { return null; }
                    @PostMapping(value = "/json", consumes = MediaType.APPLICATION_JSON_VALUE) public List<String> json(@RequestBody String payload) { return null; }
                    @PostMapping("/names") public List<String> names(@RequestBody List<String> names) { return null; }
                    """
                )
            }
        )

        def content(path):
            return self.operation(document, "post", path)["requestBody"]["content"]

        self.assertEqual(content("/items/raw"), {"text/plain": {"schema": {"type": "string"}}})
        self.assertEqual(content("/items/xml"), {"application/xml": {"schema": {"type": "string"}}})
        self.assertEqual(content("/items/json"), {"application/json": {"schema": {"type": "string"}}})
        self.assertEqual(list(content("/items/names")), ["application/json"])

    def test_multipart_upload_becomes_form_data_body(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @PostMapping("/upload")
                    public List<String> upload(@RequestParam("file") MultipartFile file, @RequestParam String note) { return null; }
                    """
                )
            }
        )
        operation = self.operation(document, "post", "/items/upload")
        schema = operation["requestBody"]["content"]["multipart/form-data"]["schema"]
        self.assertEqual(schema["properties"], {"file": {"type": "string", "format": "binary"}})
        self.assertEqual(schema["required"], ["file"])
        self.assertIn(("query", "note"), self.params(operation))


class FieldTests(SourceCase):
    def test_field_types_documentation_and_jackson_names(self):
        document = self.build(
            {
                "ItemApi.java": controller('@GetMapping("/one") public Item one() { return null; }'),
                "Item.java": java(
                    """
                    /** 说明里的 { 花括号 和 "引号 不影响解析 */
                    @Schema(description = "物品")
                    public class Item {
                        public static final String KIND = "item{";  // 行尾注释 }
                        @Schema(description = "编号", requiredMode = Schema.RequiredMode.REQUIRED, example = "A-1")
                        private String code;
                        @ApiModelProperty(value = "数量", required = true)
                        private Integer count;
                        @Schema(requiredMode = Schema.RequiredMode.NOT_REQUIRED, allowableValues = {"1", "2"})
                        private int level;
                        private Long id;
                        private BigDecimal price;
                        private double ratio;
                        private boolean enabled;
                        private LocalDateTime createdAt;
                        private Date updatedAt;
                        private UUID token;
                        private byte[] raw;
                        private String[] aliases;
                        private List<Part> parts = new ArrayList<>();
                        private Map<String, BigDecimal> prices = new HashMap<String, BigDecimal>() {{ put("a", null); }};
                        private Object anything;
                        @JsonProperty("display_name")
                        private String displayName;
                        @JsonIgnore
                        private String secret;
                        @JsonProperty(access = JsonProperty.Access.WRITE_ONLY)
                        private String password;
                        @JsonSerialize(using = ToStringSerializer.class)
                        private Long bigId;
                        @NotNull
                        private String noteOnResponse;

                        public String getCode() { return code; }

                        public static class Part { private String sku; }
                    }
                    """
                ),
            }
        )
        item = self.schema(document, "Item")
        props = item["properties"]
        self.assertEqual(item["description"], "物品")
        self.assertEqual(item["required"], ["code", "count"])  # 响应里的 @NotNull 不是必返声明
        self.assertEqual(props["code"], {"type": "string", "description": "编号", "example": "A-1"})
        self.assertEqual(props["count"], {"type": "integer", "format": "int32", "description": "数量"})
        self.assertEqual(props["level"], {"type": "integer", "format": "int32", "enum": [1, 2]})
        self.assertEqual(props["id"], {"type": "integer", "format": "int64"})
        self.assertEqual(props["price"], {"type": "number"})
        self.assertEqual(props["ratio"], {"type": "number", "format": "double"})
        self.assertEqual(props["enabled"], {"type": "boolean"})
        self.assertEqual(props["createdAt"], {"type": "string", "format": "date-time"})
        self.assertEqual(props["updatedAt"], {"type": "string", "format": "date-time"})
        self.assertEqual(props["token"], {"type": "string", "format": "uuid"})
        self.assertEqual(props["raw"], {"type": "string", "format": "byte"})
        self.assertEqual(props["aliases"], {"type": "array", "items": {"type": "string"}})
        self.assertEqual(props["parts"], {"type": "array", "items": {"$ref": "#/components/schemas/Part"}})
        self.assertEqual(props["prices"], {"type": "object", "additionalProperties": {"type": "number"}})
        self.assertEqual(props["anything"], {})
        self.assertEqual(props["display_name"], {"type": "string"})
        self.assertEqual(props["password"], {"type": "string", "writeOnly": True})
        self.assertEqual(props["bigId"]["x-platform-serializer"], "ToStringSerializer")
        self.assertEqual(props["noteOnResponse"], {"type": "string"})
        for absent in ("KIND", "secret", "displayName"):
            self.assertNotIn(absent, props)
        self.assertEqual(self.schema(document, "Part")["properties"], {"sku": {"type": "string"}})
        self.assertEqual(schema_issues(resolve_schema({"$ref": "#/components/schemas/Item"}, document)), [])

    def test_several_declarators_on_one_line_are_all_read(self):
        document = self.build(
            {
                "Paths.java": java(
                    'public final class Paths { public static final String BASE = "/multi", ONE = BASE + "/one", TWO = BASE + "/two"; }'
                ),
                "ItemApi.java": controller(
                    """
                    @GetMapping(Paths.ONE) public Multi one() { return null; }
                    @GetMapping(Paths.TWO) public Multi two() { return null; }
                    """,
                    head="@RestController",
                ),
                "Multi.java": java(
                    """
                    public class Multi {
                        private int a = 1, b = 2;
                        private String first, second = "x,y", third;
                        private Map<String, Integer> counts = new HashMap<String, Integer>(), totals;
                        private List<String> tags = Arrays.asList("p", "q"), labels = new ArrayList<>();
                        private long[] ids = {1L, 2L}, more[] = {{3L}};
                        private boolean flag = a < b, other;
                    }
                    """
                ),
            }
        )
        self.assertEqual(sorted(document["paths"]), ["/multi/one", "/multi/two"])
        props = self.schema(document, "Multi")["properties"]
        self.assertEqual(
            list(props),
            ["a", "b", "first", "second", "third", "counts", "totals", "tags", "labels", "ids", "more", "flag"],
        )
        self.assertEqual(props["b"], {"type": "integer", "format": "int32"})
        self.assertEqual(
            props["totals"], {"type": "object", "additionalProperties": {"type": "integer", "format": "int32"}}
        )
        self.assertEqual(props["labels"], {"type": "array", "items": {"type": "string"}})
        self.assertEqual(props["more"]["items"]["items"], {"type": "integer", "format": "int64"})

    def test_enum_constants_become_enum_and_custom_wire_values_stay_unresolved(self):
        document = self.build(
            {
                "ItemApi.java": controller('@GetMapping("/one") public Holder one() { return null; }'),
                "Holder.java": java("public class Holder { private Plain plain; private Coded coded; }"),
                "Plain.java": java(
                    """
                    public enum Plain implements Labeled {
                        DRAFT("草稿"), ACTIVE("生效") { @Override public String label() { return "x;"; } }, CLOSED("关闭");

                        private final String label;
                        Plain(String label) { this.label = label; }
                        public String label() { return label; }
                    }
                    """
                ),
                "Coded.java": java(
                    """
                    public enum Coded {
                        A(1), B(2);
                        @JsonValue
                        private final int code;
                        Coded(int code) { this.code = code; }
                    }
                    """
                ),
            }
        )
        props = self.schema(document, "Holder")["properties"]
        self.assertEqual(props["plain"], {"type": "string", "enum": ["DRAFT", "ACTIVE", "CLOSED"]})
        self.assertIn("@JsonValue", props["coded"][UNRESOLVED])

    def test_records_and_nested_types_are_read(self):
        document = self.build(
            {
                "ItemApi.java": controller('@GetMapping("/one") public Outer.Point one() { return null; }'),
                "Outer.java": java(
                    """
                    public class Outer {
                        public record Point(int x, @Schema(description = "纵向") Integer y, Kind kind) {
                            public int sum() { return x + y; }
                        }
                        public enum Kind { A, B }
                    }
                    """
                ),
            }
        )
        self.assertEqual(
            self.schema(document, "Point")["properties"],
            {
                "x": {"type": "integer", "format": "int32"},
                "y": {"type": "integer", "format": "int32", "description": "纵向"},
                "kind": {"type": "string", "enum": ["A", "B"]},
            },
        )


class ConstraintTests(SourceCase):
    FORM = java(
        """
        public class Form {
            @NotNull private Long id;
            @NotBlank private String name;
            @NotEmpty private List<String> tags;
            @Size(min = 2, max = Limits.MAX) private String title;
            @Size(max = 5) private List<Long> ids;
            @Min(1) @Max(value = 100) private Integer count;
            @DecimalMin(value = "0.01", inclusive = false) @Digits(integer = 6, fraction = 2) private BigDecimal amount;
            @Digits(integer = 3, fraction = 0) private Integer small;
            @Digits(integer = 4, fraction = 1) private String text;
            @Positive private Long positive;
            @Pattern(regexp = "^\\\\d{11}$") private String mobile;
            @Email private String mail;
            @NotNull(groups = Update.class) private Long version;
            @Size(max = Unknown.LIMIT) private String remark;
            @Schema(requiredMode = Schema.RequiredMode.NOT_REQUIRED) @NotNull private String optional;
            @Valid @NotNull private Child child;
            private Child loose;
            interface Update {}
        }
        """
    )
    FILES = {
        "Form.java": FORM,
        "Limits.java": java("public final class Limits { public static final int MAX = 64; private Limits() {} }"),
        "Child.java": java("public class Child { @NotBlank private String label; }"),
    }

    def test_jsr303_constraints_apply_when_the_parameter_is_validated(self):
        document = self.build(
            {
                **self.FILES,
                "ItemApi.java": controller(
                    '@PostMapping("/save") public List<String> save(@Valid @RequestBody Form form) { return null; }'
                ),
            }
        )
        body = self.operation(document, "post", "/items/save")["requestBody"]
        self.assertEqual(body["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/Form.validated"})
        self.assertNotIn("x-platform-validation", body)
        form = self.schema(document, "Form.validated")
        props = form["properties"]
        # optional 同时带 @NotNull 与 NOT_REQUIRED：运行时校验会拒绝缺失值，记为必填并标出矛盾
        self.assertEqual(form["required"], ["id", "name", "tags", "optional", "child"])
        self.assertIn("@NotNull", props["optional"][tool.CONFLICT])
        self.assertIn("NOT_REQUIRED", props["optional"][tool.CONFLICT])
        self.assertEqual(document[tool.SOURCE_REPORT]["requiredConflicts"], 1)
        self.assertEqual([name for name, schema in props.items() if tool.CONFLICT in schema], ["optional"])
        self.assertEqual(props["name"], {"type": "string", "minLength": 1})
        self.assertEqual(props["tags"], {"type": "array", "items": {"type": "string"}, "minItems": 1})
        self.assertEqual(props["title"], {"type": "string", "minLength": 2, "maxLength": 64})
        self.assertEqual(props["ids"]["maxItems"], 5)
        self.assertEqual(props["count"], {"type": "integer", "format": "int32", "minimum": 1, "maximum": 100})
        self.assertEqual(
            props["amount"],
            {"type": "number", "minimum": 0.01, "exclusiveMinimum": True, "maximum": 999999.99, "multipleOf": 0.01},
        )
        self.assertEqual(props["small"], {"type": "integer", "format": "int32", "maximum": 999, "minimum": -999})
        self.assertEqual(props["text"], {"type": "string", "pattern": r"^-?\d{1,4}(\.\d{1,1})?$"})
        self.assertEqual(props["positive"]["minimum"], 0)
        self.assertTrue(props["positive"]["exclusiveMinimum"])
        self.assertEqual(props["mobile"], {"type": "string", "pattern": r"^\d{11}$"})
        self.assertEqual(props["mail"], {"type": "string", "format": "email"})
        self.assertEqual(len(props["version"]["x-platform-unapplied-constraints"]), 1)
        self.assertNotIn("maxLength", props["remark"])
        self.assertEqual(len(props["remark"]["x-platform-unapplied-constraints"]), 1)
        # @Valid 的嵌套对象继续生效，没有 @Valid 的不生效
        self.assertEqual(props["child"], {"$ref": "#/components/schemas/Child.validated"})
        self.assertEqual(props["loose"], {"$ref": "#/components/schemas/Child"})
        self.assertEqual(self.schema(document, "Child.validated")["required"], ["label"])
        self.assertNotIn("required", self.schema(document, "Child"))

    def test_constraints_are_not_written_when_validation_is_not_activated(self):
        document = self.build(
            {
                **self.FILES,
                "ItemApi.java": controller(
                    """
                    @PostMapping("/plain") public List<String> plain(@RequestBody Form form) { return null; }
                    @PostMapping("/grouped") public List<String> grouped(@Validated(Form.Update.class) @RequestBody Form form) { return null; }
                    @GetMapping("/query") public List<String> query(Form form) { return null; }
                    @GetMapping("/inline") public List<String> inline(@RequestParam @NotBlank @Size(max = 8) String q) { return null; }
                    """
                ),
            }
        )
        for path, word in (("/items/plain", "没有 @Valid"), ("/items/grouped", "校验分组")):
            body = self.operation(document, "post", path)["requestBody"]
            self.assertEqual(body["content"]["application/json"]["schema"], {"$ref": "#/components/schemas/Form"})
            self.assertIn(word, body["x-platform-validation"])
        form = self.schema(document, "Form")
        self.assertNotIn("required", form)
        # 校验不生效时没有矛盾可言：文档声明照旧
        self.assertNotIn(tool.CONFLICT, form["properties"]["optional"])
        self.assertEqual(document[tool.SOURCE_REPORT]["requiredConflicts"], 0)
        self.assertEqual(form["properties"]["title"], {"type": "string"})
        query = self.operation(document, "get", "/items/query")
        self.assertFalse(any(item["required"] for item in query["parameters"]))
        self.assertTrue(any("没有 @Valid" in note for note in query[tool.UNRESOLVED_INPUTS]))
        inline = self.params(self.operation(document, "get", "/items/inline"))[("query", "q")]
        self.assertEqual(inline["schema"], {"type": "string"})  # 控制器没有 @Validated，行内约束不生效

    def test_validated_query_object_and_class_level_validated_inline_constraints(self):
        document = self.build(
            {
                **self.FILES,
                "ItemApi.java": controller(
                    """
                    @GetMapping("/query") public List<String> query(@Valid Form form) { return null; }
                    @GetMapping("/inline") public List<String> inline(@RequestParam(required = false) @NotBlank @Size(max = 8) String q) { return null; }
                    """,
                    head='@Validated\n@RestController\n@RequestMapping("/items")',
                ),
            }
        )
        params = self.params(self.operation(document, "get", "/items/query"))
        self.assertTrue(params[("query", "id")]["required"])
        self.assertEqual(params[("query", "count")]["schema"]["maximum"], 100)
        self.assertFalse(params[("query", "title")]["required"])
        inline = self.params(self.operation(document, "get", "/items/inline"))[("query", "q")]
        self.assertTrue(inline["required"])
        self.assertEqual(inline["schema"], {"type": "string", "minLength": 1, "maxLength": 8})
        # 展开成 query 参数的字段同样标出矛盾并计数
        optional = params[("query", "optional")]
        self.assertTrue(optional["required"])
        self.assertIn("NOT_REQUIRED", optional["schema"][tool.CONFLICT])
        self.assertEqual(document[tool.SOURCE_REPORT]["requiredConflicts"], 1)


class ResponseTests(SourceCase):
    def test_generic_wrappers_expand_from_the_class_definitions_that_were_read(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @GetMapping("/page") public Wrap<Slice<Item>> page() { return null; }
                    @GetMapping("/one") public ResponseEntity<Wrap<Item>> one() { return null; }
                    @GetMapping("/names") public Wrap<List<String>> names() { return null; }
                    @GetMapping("/none") public Wrap<Void> none() { return null; }
                    """
                ),
                # 信封与分页容器的字段名故意不同于平台默认画像：工具不预设任何信封
                "Wrap.java": java("public class Wrap<T> { private String status; private T payload; }"),
                "Slice.java": java("public class Slice<E> { private List<E> rows; private long count; }"),
                "Item.java": java("public class Item { private Long id; }"),
            }
        )

        def response(path):
            schema = self.operation(document, "get", path)["responses"]["200"]["content"]["application/json"]["schema"]
            return resolve_schema(schema, document)

        page = response("/items/page")
        self.assertEqual(sorted(page["properties"]), ["payload", "status"])
        payload = page["properties"]["payload"]
        self.assertEqual(sorted(payload["properties"]), ["count", "rows"])
        self.assertEqual(
            payload["properties"]["rows"]["items"]["properties"], {"id": {"type": "integer", "format": "int64"}}
        )
        self.assertEqual(response("/items/one")["properties"]["payload"]["properties"]["id"]["format"], "int64")
        self.assertEqual(
            response("/items/names")["properties"]["payload"], {"type": "array", "items": {"type": "string"}}
        )
        self.assertEqual(response("/items/none")["properties"]["payload"], {})
        self.assertEqual(
            sorted(document["components"]["schemas"]),
            ["Item", "Slice_Item", "Wrap_Item", "Wrap_List_String", "Wrap_Slice_Item", "Wrap_Void"],
        )

    def test_status_files_void_and_manually_written_responses(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @PostMapping("/a") @ResponseStatus(HttpStatus.CREATED) public Item created() { return null; }
                    @DeleteMapping("/b") @ResponseStatus(HttpStatus.NO_CONTENT) public void removed() {}
                    @GetMapping("/c") public ResponseEntity<byte[]> file() { return null; }
                    @GetMapping(value = "/d", produces = "text/csv") public byte[] csv() { return null; }
                    @GetMapping("/e") public void export(HttpServletResponse response) {}
                    @PostMapping("/login") public Item login(HttpServletResponse response) { return null; }
                    @GetMapping("/f") public String text() { return null; }
                    @GetMapping("/g") public ResponseEntity<?> wildcard() { return null; }
                    @GetMapping("/h") public <T> Wrap<T> generic() { return null; }
                    """
                ),
                "Wrap.java": java("public class Wrap<T> { private T payload; }"),
                "Item.java": java("public class Item { private Long id; }"),
            }
        )

        def responses(method, path):
            return self.operation(document, method, path)["responses"]

        self.assertEqual(list(responses("post", "/items/a")), ["201"])
        self.assertEqual(responses("delete", "/items/b"), {"204": {"description": "无响应体"}})
        binary = {"schema": {"type": "string", "format": "binary"}}
        self.assertEqual(responses("get", "/items/c")["200"]["content"], {"application/octet-stream": binary})
        self.assertEqual(responses("get", "/items/d")["200"]["content"], {"text/csv": binary})
        self.assertIn("HttpServletResponse", responses("get", "/items/e")["200"][UNRESOLVED])
        # 有返回值的方法即使注入了 response（写 cookie、响应头），响应体仍是返回值
        self.assertEqual(
            responses("post", "/items/login")["200"]["content"]["application/json"]["schema"],
            {"$ref": "#/components/schemas/Item"},
        )
        self.assertIn("String", responses("get", "/items/f")["200"][UNRESOLVED])
        wildcard = responses("get", "/items/g")["200"]["content"]["application/json"]["schema"]
        self.assertIn("通配符", wildcard[UNRESOLVED])
        outside = self.build(
            {"Other.java": controller('@GetMapping("/p") public Wrap<Lib<Item>> p() { return null; }', name="Other")}
        )
        self.assertIn("Wrap_Lib", outside["components"]["schemas"])  # 组件名保留解析不到的类型名，便于补桩
        generic = resolve_schema(responses("get", "/items/h")["200"]["content"]["application/json"]["schema"], document)
        self.assertEqual(schema_issues(generic), ["泛型参数 T 未绑定"])


class UnresolvedTests(SourceCase):
    FILES = {
        "ItemApi.java": controller('@GetMapping("/one") public Item one() { return null; }'),
        "Item.java": java(
            """
            import vendor.lib.Money;
            import vendor.lib.Base;

            public class Item extends Base {
                private Long id;
                private Money price;
                private Shape shape;
                private List rawList;
                private transient String cache;
            }
            """
        ),
        "Shape.java": java("public interface Shape { String name(); }"),
    }

    def test_types_outside_the_source_root_are_marked_unresolved(self):
        document = self.build(self.FILES)
        item = self.schema(document, "Item")
        self.assertEqual(item["properties"]["id"], {"type": "integer", "format": "int64"})
        self.assertEqual(item["properties"]["price"], {UNRESOLVED: "类型 Money 不在源码根内"})
        self.assertIn("接口", item["properties"]["shape"][UNRESOLVED])
        self.assertIn("元素类型", item["properties"]["rawList"]["items"][UNRESOLVED])
        self.assertIn("父类 Base", item[tool.PARTIAL])
        self.assertIn("transient 字段 cache", item[tool.PARTIAL])
        self.assertNotIn("cache", item["properties"])
        report = document[tool.SOURCE_REPORT]
        self.assertEqual({entry["name"] for entry in report["unresolvedTypes"]}, {"Money", "Base"})
        # 生成器按既有约定把含 unresolved 的响应整体当作未解析，不拍平成空对象
        _, _, spec = next(iter(iter_openapi_operations(document)))
        self.assertEqual(rules.walk_response(spec, rules.build_profile())["kind"], "unresolved")

    def test_stub_root_supplies_type_definitions_without_adding_operations(self):
        stubs = {
            "../vendor/lib/Money.java": "package vendor.lib;\npublic class Money { private String currency; private java.math.BigDecimal value; }\n",
            "../vendor/lib/Base.java": "package vendor.lib;\npublic class Base { private String createdBy; }\n",
            "StubApi.java": controller(
                '@GetMapping("/stub") public List<String> stub() { return null; }', name="StubApi"
            ),
        }
        document = self.build(self.FILES, stubs=stubs)
        self.assertEqual(list(document["paths"]), ["/items/one"])
        item = self.schema(document, "Item")
        self.assertEqual(list(item["properties"]), ["createdBy", "id", "price", "shape", "rawList"])
        self.assertEqual(item["properties"]["price"], {"$ref": "#/components/schemas/Money"})
        self.assertEqual(self.schema(document, "Money")["properties"]["value"], {"type": "number"})
        self.assertEqual(document[tool.SOURCE_REPORT]["unresolvedTypes"], [])

    def test_same_simple_name_is_resolved_by_java_visibility_not_by_guessing(self):
        document = self.build(
            {
                "ItemApi.java": controller(
                    """
                    @GetMapping("/a") public Detail a() { return null; }
                    @GetMapping("/b") public demo.other.Detail b() { return null; }
                    @GetMapping("/c") public Lonely c() { return null; }
                    """
                ),
                "Detail.java": java("public class Detail { private String here; }"),
                "other/Detail.java": java("public class Detail { private String there; }", package="demo.other"),
                "other/Lonely.java": java("public class Lonely { private String x; }", package="demo.other"),
                "copy/Detail.java": java("public class Detail { private String duplicate; }"),
            }
        )

        def schema(path):
            return self.operation(document, "get", path)["responses"]["200"]["content"]["application/json"]["schema"]

        # demo.Detail 在源码根内有两处定义：不挑一个
        self.assertIn("2 处同名定义", schema("/items/a")[UNRESOLVED])
        self.assertEqual(resolve_schema(schema("/items/b"), document)["properties"], {"there": {"type": "string"}})
        # 别的包里唯一的同名类没有 import，不算可见
        self.assertEqual(schema("/items/c"), {UNRESOLVED: "类型 Lonely 不在源码根内"})

    def test_class_level_naming_strategy_is_not_guessed(self):
        document = self.build(
            {
                "ItemApi.java": controller('@GetMapping("/one") public Item one() { return null; }'),
                "Item.java": java(
                    "@JsonNaming(SnakeCaseStrategy.class)\npublic class Item { private String itemName; }"
                ),
            }
        )
        self.assertIn("@JsonNaming", self.schema(document, "Item")[UNRESOLVED])


SAMPLE = {
    "OrderApi.java": controller(
        """
        @GetMapping("/page")
        public Reply<Paged<Order>> page(@Valid OrderQuery query) { return null; }

        @GetMapping("/{id}")
        public Reply<Order> detail(@PathVariable Long id) { return null; }

        @PostMapping("/create")
        public Reply<Long> create(@Valid @RequestBody OrderForm form) { return null; }
        """,
        head='@RestController\n@RequestMapping("/orders")',
        name="OrderApi",
    ),
    "Reply.java": java(ENVELOPE),
    "Paged.java": java(PAGE),
    "State.java": java("public enum State { PENDING, PAID, CLOSED }"),
    "Order.java": java(
        """
        public class Order {
            @Schema(requiredMode = Schema.RequiredMode.REQUIRED) private Long id;
            private State state;
            private String title;
        }
        """
    ),
    "OrderQuery.java": java(
        """
        public class OrderQuery {
            private Integer current;
            private Integer size;
            @NotNull private Long shopId;
            private State state;
            private String keyword;
        }
        """
    ),
    "OrderForm.java": java(
        """
        public class OrderForm {
            @NotBlank @Size(max = 32) private String title;
            @NotNull private State state;
            @Min(1) private Integer quantity;
        }
        """
    ),
}

LOW_CONFIDENCE_KINDS = {
    "R": {"field_contract", "enum_field_contract"},
    "F": {"baseline_no_filter", "enum_each_value"},
    "E": {"missing_required", "invalid_enum", "body_missing_required", "body_enum_violation"},
    "D": {"enum_group_reconcile"},
}


class GeneratorIntegrationTests(SourceCase):
    def setUp(self):
        super().setUp()
        rules.use_profile(rules.build_profile())
        self.addCleanup(rules.use_profile, None)
        self.addCleanup(rules.use_contract_source, None)

    def derive(self, document: dict) -> dict:
        rules.use_contract_source(document)
        out = {"R": [], "F": [], "E": [], "D": []}
        for method, path, spec in iter_openapi_operations(document, "/svc"):
            results = {
                "R": gen_r.derive_for_op(method, path, spec, {}),
                "F": gen_f.derive_for_op(method, path, spec, {}),
                "E": gen_e.derive_for_op(method, path, spec, {}),
                "D": gen_d.derive_for_op(method, path, spec, {}, {}),
            }
            for series, result in results.items():
                out[series].extend((result or {}).get("candidates", []))
        return out

    def test_snapshot_feeds_profile_suggest_and_all_four_generators(self):
        document = self.build(SAMPLE, prefix="/svc")
        tool.write_snapshot(document, self.out, [self.root])
        loaded = load_openapi_snapshot(self.out)
        self.assertEqual(loaded, json.loads(json.dumps(document)))

        report = candidate_profile.analyse(loaded, rules.active_profile(), "/svc")
        self.assertEqual(report["operations"], {"total": 3, "byMethod": {"GET": 2, "POST": 1}})
        self.assertEqual(report["contractSource"]["confidence"], "low")
        self.assertEqual(report["suggested"], {})  # 合成样例的信封与分页字段正好是平台默认画像
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            candidate_profile._print_suggest(report)
        self.assertIn("static-source（低可信）", stream.getvalue())

        candidates = self.derive(loaded)
        kinds = {series: {item["kind"] for item in items} for series, items in candidates.items()}
        self.assertLessEqual({"contract_base", "page_envelope", "field_contract", "enum_field_contract"}, kinds["R"])
        self.assertLessEqual({"baseline_no_filter", "enum_each_value", "page_dedup"}, kinds["F"])
        self.assertLessEqual({"missing_required", "body_missing_required", "body_maxlength", "page_abuse"}, kinds["E"])
        self.assertLessEqual({"total_reconcile", "enum_group_reconcile", "record_fields_reconcile"}, kinds["D"])
        self.assertNotIn("response_schema_unresolved", kinds["R"])
        self.assertNotIn("request_schema_unresolved", kinds["E"])

    def test_low_confidence_source_marks_required_and_enum_candidates_uncertain(self):
        document = self.build(SAMPLE, prefix="/svc")
        low = self.derive(document)
        for series, expected in LOW_CONFIDENCE_KINDS.items():
            flagged = {item["kind"] for item in low[series] if item.get("contractConfidence") == "low"}
            self.assertLessEqual(expected, flagged, series)
            for item in low[series]:
                if item.get("contractConfidence") == "low":
                    self.assertTrue(item["uncertain"])
                    self.assertNotEqual(item["tier"], "mechanical")
                    self.assertIn("static-source", item["confirmation"])
        # 分页行字段里有必返声明才算依赖 required；基线里带必填参数同理
        baseline = next(item for item in low["F"] if item["kind"] == "baseline_no_filter")
        self.assertEqual(baseline["requiredParams"], ["shopId"])

    def test_same_document_without_the_marker_keeps_previous_tiers(self):
        document = self.build(SAMPLE, prefix="/svc")
        exported = {key: value for key, value in document.items() if key != tool.CONTRACT_SOURCE}
        # 必填类 E 候选还要求 Pack 声明了 validation 类拒绝；这里只比较快照来源标记的影响
        from error_contract import parse_error_contract

        validation = parse_error_contract(
            {"framework": {"body_fields": ["error"], "rules": [{"category": "validation", "http_status": [400]}]}}
        )
        patcher = patch.object(gen_e, "ERROR_CONTRACT", validation)
        patcher.start()
        self.addCleanup(patcher.stop)
        normal = self.derive(exported)
        self.assertFalse(any("contractConfidence" in item for items in normal.values() for item in items))
        tiers = {item["kind"]: item["tier"] for item in normal["E"]}
        self.assertEqual(tiers["body_missing_required"], "mechanical")
        self.assertEqual(tiers["missing_required"], "mechanical")
        low = self.derive(document)
        self.assertEqual(
            {series: [item["key"] for item in items] for series, items in low.items()},
            {series: [item["key"] for item in items] for series, items in normal.items()},
        )

    def test_only_low_confidence_markers_change_finalize(self):
        for source in (None, {}, {"origin": "export"}, {"origin": "export", "confidence": "high"}, "static-source"):
            with self.subTest(source=source):
                rules.use_contract_source({rules.CONTRACT_SOURCE_KEY: source})
                candidate = rules.finalize("E", [{"kind": "missing_required"}])[0]
                self.assertEqual(candidate["tier"], "mechanical")
                self.assertNotIn("uncertain", candidate)
        rules.use_contract_source({rules.CONTRACT_SOURCE_KEY: {"confidence": "low"}})
        candidate = rules.finalize("F", [{"kind": "enum_each_value", "confirmation": "已有说明"}])[0]
        self.assertEqual(candidate["tier"], "confirm")
        self.assertTrue(candidate["confirmation"].startswith("已有说明；"))
        self.assertIn("unknown", candidate["confirmation"])
        self.assertEqual(
            rules.declared_constraint_basis({"kind": "x", "fields": [{"required": True, "enum": ["A"]}]}),
            ["required", "enum"],
        )
        self.assertEqual(rules.declared_constraint_basis({"kind": "page_abuse", "fields": [{"required": False}]}), [])


class CommandTests(SourceCase):
    def run_main(self, *argv) -> tuple[int | None, str, str]:
        stdout, stderr, code = io.StringIO(), io.StringIO(), None
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = tool.main([str(item) for item in argv])
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def snapshot_tree(self) -> dict:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes() for path in self.root.rglob("*") if path.is_file()
        }

    def test_writes_snapshot_outside_the_source_root_and_leaves_sources_untouched(self):
        self.write(SAMPLE)
        before = self.snapshot_tree()
        code, out, _ = self.run_main("--source-root", self.root, "--path-prefix", "/svc", "--output", self.out)
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot_tree(), before)
        document = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(document[tool.CONTRACT_SOURCE]["origin"], "static-source")
        self.assertEqual(document[tool.CONTRACT_SOURCE]["confidence"], "low")
        self.assertIn("生成接口 3 个", out)
        self.assertNotIn(str(self.root), self.out.read_text(encoding="utf-8"))
        # 同一输入重复生成的内容一致，便于比对
        first = self.out.read_bytes()
        self.assertEqual(self.run_main("--source-root", self.root, "--path-prefix", "/svc", "--output", self.out)[0], 0)
        self.assertEqual(self.out.read_bytes(), first)

    def test_refuses_to_write_into_the_source_root(self):
        self.write(SAMPLE)
        target = self.root / "contracts" / "openapi.json"
        code, _, err = self.run_main("--source-root", self.root, "--output", target)
        self.assertEqual(code, 2)
        self.assertIn("只读源码根", err)
        self.assertFalse(target.exists())

    def test_does_not_replace_a_snapshot_it_did_not_generate_unless_forced(self):
        self.write(SAMPLE)
        self.out.parent.mkdir(parents=True)
        exported = json.dumps({"openapi": "3.0.1", "paths": {"/real": {"get": {}}}})
        self.out.write_text(exported, encoding="utf-8")
        code, _, err = self.run_main("--source-root", self.root, "--output", self.out)
        self.assertEqual(code, 2)
        self.assertIn("--force", err)
        self.assertEqual(self.out.read_text(encoding="utf-8"), exported)
        self.assertEqual(self.run_main("--source-root", self.root, "--output", self.out, "--force")[0], 0)
        self.assertIn("/orders/page", json.loads(self.out.read_text(encoding="utf-8"))["paths"])

    def test_output_pointing_at_a_directory_is_a_command_line_error(self):
        self.write(SAMPLE)
        folder = self.out.parent
        folder.mkdir(parents=True)
        for extra in ((), ("--force",)):
            with self.subTest(force=bool(extra)):
                code, _, err = self.run_main("--source-root", self.root, "--output", folder, *extra)
                self.assertEqual(code, 2)
                self.assertIn("指向的是目录", err)
                self.assertNotIn("Traceback", err)
        self.assertEqual(list(folder.iterdir()), [])

    def test_defaults_come_from_the_selected_pack_configuration(self):
        self.write(SAMPLE)
        pack_root = Path(self._tmp.name) / "packs" / "sample_pack"
        with (
            patch("project_inputs.project_code_root", return_value=self.root),
            patch("project_inputs.project_input_path", return_value=None),
            patch("project_inputs.init_project_pack", return_value=({"id": "sample_pack", "root": pack_root},)),
        ):
            code, out, _ = self.run_main("--path-prefix", "/svc")
        self.assertEqual(code, 0)
        target = pack_root / "contracts" / tool.DEFAULT_OUTPUT_NAME
        self.assertIn("/svc/orders/page", json.loads(target.read_text(encoding="utf-8"))["paths"])

        configured = pack_root / "contracts" / "baseline.json"
        with (
            patch("project_inputs.project_code_root", return_value=self.root),
            patch("project_inputs.project_input_path", return_value=configured),
        ):
            self.assertEqual(self.run_main()[0], 0)
        self.assertTrue(configured.is_file())

        with patch("project_inputs.project_code_root", return_value=None):
            code, _, err = self.run_main("--output", self.out)
        self.assertEqual(code, 2)
        self.assertIn("PLATFORM_BIZ_CODE_ROOT", err)

    def test_dry_run_reports_without_writing_and_empty_sources_are_rejected(self):
        self.write(SAMPLE)
        code, out, _ = self.run_main("--source-root", self.root, "--output", self.out, "--dry-run", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["operations"], 3)
        self.assertIsNone(json.loads(out)["output"])
        self.assertFalse(self.out.exists())

        empty = Path(self._tmp.name) / "empty"
        (empty / "src").mkdir(parents=True)
        (empty / "src" / "Plain.java").write_text("package x;\npublic class Plain { private String a; }\n")
        code, _, err = self.run_main("--source-root", empty, "--output", self.out)
        self.assertEqual(code, 2)
        self.assertIn("拒绝生成空快照", err)
        code, _, err = self.run_main("--source-root", empty / "missing", "--output", self.out)
        self.assertEqual(code, 2)
        self.assertIn("源码根不存在", err)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
