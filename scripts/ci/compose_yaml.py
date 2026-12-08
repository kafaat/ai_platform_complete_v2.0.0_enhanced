"""Load Compose YAML as data for validators, without implementing Compose merging."""

from __future__ import annotations

from typing import Any

import yaml


class DataLoader(yaml.SafeLoader):
    """Safe YAML plus Compose data-only merge tags; reject duplicate explicit keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        explicit: set[Any] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            if key in explicit:
                raise ValueError("duplicate_yaml_key")
            explicit.add(key)
        self.flatten_mapping(node)
        return super().construct_mapping(node, deep=deep)


def _compose_tag(loader: DataLoader, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
        return None if value in ("", "null", "~") else value
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    raise ValueError("invalid_compose_tag")


DataLoader.add_constructor("!reset", _compose_tag)
DataLoader.add_constructor("!override", _compose_tag)
