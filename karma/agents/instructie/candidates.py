"""Recognize candidate output formats; never collect relation names or wrapper metadata."""


def flat_strings(value):
    return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)


def candidate_shape(value, relations):
    if flat_strings(value):
        return "字符串数组"
    if isinstance(value, dict):
        if "抽取结果" in value:
            return "含抽取结果的包装对象"
        if value and all(k in relations for k in value):
            return "按关系名分组的对象"
    if isinstance(value, list) and value:
        if all(isinstance(v, dict) for v in value):
            return "对象数组"
        if all(isinstance(v, list) for v in value):
            return "嵌套数组"
    return "其他 JSON 结构"


def candidate_strings(value, relations):
    """Normalize known alternatives or raise on ambiguous/mixed content."""
    if flat_strings(value):
        return list(dict.fromkeys(v.strip() for v in value))
    if isinstance(value, dict):
        if "抽取结果" in value:
            return candidate_strings(value["抽取结果"], relations)
        for head, tail in (("head", "tail"), ("主体", "客体"), ("subject", "object")):
            if head in value and tail in value:
                pair = [value[head], value[tail]]
                if flat_strings(pair):
                    return candidate_strings(pair, relations)
        if value and all(k in relations for k in value):
            groups = value.values()
        elif value.get("关系", value.get("关系名称")) in relations:
            for key in ("实体", "实体列表"):
                if key in value and flat_strings(value[key]):
                    return candidate_strings(value[key], relations)
            raise ValueError("Missing entity list in relation group")
        else:
            raise ValueError("Unrecognized candidate object")
    elif isinstance(value, list):
        groups = []
        for row in value:
            if isinstance(row, list):
                if len(row) != 3 or not flat_strings(row) or row[1] not in relations:
                    raise ValueError("Expected a head/relation/tail array")
                row = [row[0], row[2]]
            elif not isinstance(row, dict):
                raise ValueError("Unrecognized candidate array item")
            groups.append(row)
    else:
        raise ValueError("Unrecognized candidate result")
    return list(dict.fromkeys(name for group in groups for name in candidate_strings(group, relations)))
