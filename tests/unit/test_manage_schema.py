import re
import sys
import unittest
from unittest.mock import MagicMock, patch

import ldapsm.__main__ as manage_schema


NUMBER = re.compile(rb"^\{(\d+)\}")


class Server:
    dn = "cn={0}demo,cn=schema,cn=config"

    def __init__(self, **values):
        """Args: values: Definitions of cn={0}demo without their numbers, none when there is no entry yet."""
        self.values = values
        self.operations = []

    def simple_bind_s(self, dn, password):
        pass

    def unbind_s(self):
        pass

    def search_s(self, base, scope, filterstr=None, attrlist=None):
        return [(self.dn, {name: self.numbered(name) for name in self.values})] if self.values else []

    def add_s(self, dn, modlist):
        self.values = {"olcAttributeTypes": [], "olcObjectClasses": []}
        self.added = (dn, dict(modlist))

    def numbered(self, name):
        return [b"{%d}%s" % (place, value) for place, value in enumerate(self.values[name])]

    def modify_s(self, dn, changes):
        for operation, name, values in changes:
            self.operations.append(operation)
            for value in values:
                if operation == manage_schema.ldap.MOD_DELETE:
                    del self.values[name][self.numbered(name).index(value)]
                elif operation == manage_schema.ldap.MOD_ADD:
                    place = NUMBER.match(value)
                    at = int(place.group(1)) if place else len(self.values[name])
                    self.values[name].insert(at, NUMBER.sub(b"", value))
                else:
                    self.values[name] = [value]


class TestAttributeTypes(unittest.TestCase):
    def write(self, server, option, *definitions):
        words = [word for definition in definitions for word in (option, definition)]
        with (
            patch.object(manage_schema.ldap, "initialize", return_value=server),
            patch.object(sys, "argv", ["ldapsm", "-n", "demo", *words]),
        ):
            manage_schema.main()

    def setUp(self):
        self.server = Server(olcAttributeTypes=[b"( 1.2.10 NAME 'a' )", b"( 1.2.11 NAME 'b' SUP a )"])

    def test_a_name_the_server_does_not_know_gets_an_entry_of_its_own(self):
        server = Server()
        self.write(server, "-a", "( 1.2.1 NAME 'c' )")
        self.assertEqual(server.added, (server.dn, {"objectClass": [b"top", b"olcSchemaConfig"], "cn": [b"{0}demo"]}))
        self.assertEqual(server.values["olcAttributeTypes"], [b"( 1.2.1 NAME 'c' )"])

    def test_a_new_type_joins_the_others(self):
        self.write(self.server, "-a", "( 1.2.1 NAME 'c' )")
        self.assertEqual(
            self.server.values["olcAttributeTypes"],
            [b"( 1.2.10 NAME 'a' )", b"( 1.2.11 NAME 'b' SUP a )", b"( 1.2.1 NAME 'c' )"],
        )

    def test_a_new_text_takes_the_place_of_the_old_one(self):
        self.write(self.server, "-a", "( 1.2.10 NAME 'a' DESC 'new' )")
        self.assertEqual(
            self.server.values["olcAttributeTypes"],
            [b"( 1.2.10 NAME 'a' DESC 'new' )", b"( 1.2.11 NAME 'b' SUP a )"],
        )
        self.assertNotIn(manage_schema.ldap.MOD_REPLACE, self.server.operations)

    def test_a_second_run_changes_nothing(self):
        self.write(self.server, "-a", "( 1.2.10  NAME 'a' )", "( 1.2.11 NAME 'b' SUP a )")
        self.assertEqual(self.server.operations, [])

    def test_a_second_run_leaves_the_object_classes_alone(self):
        classes = ["( 1.2.20 NAME 'k' AUXILIARY )", "( 1.2.21 NAME 'l' AUXILIARY )"]
        server = Server(olcObjectClasses=[text.encode() for text in classes])
        self.write(server, "-c", *classes)
        self.assertEqual(server.operations, [])

    def test_a_definition_without_a_number_ends_the_run_before_any_change(self):
        for option in ("-a", "-c"):
            for broken in ("( NAME 'd' )", "( . NAME 'd' )", "( NAME 'd' DESC '(1.2.3)' )"):
                with self.subTest(option=option, broken=broken):
                    with self.assertRaises(SystemExit) as stop:
                        self.write(self.server, option, "( 1.2.1 NAME 'c' )", broken)
                    self.assertEqual(stop.exception.code, 1)
        self.assertEqual(self.server.operations, [])

    def test_spaces_inside_a_quoted_text_count_as_a_change(self):
        server = Server(olcAttributeTypes=[b"( 1.2.10 NAME 'a' DESC 'two  spaces' )"])
        self.write(server, "-a", "( 1.2.10 NAME 'a' DESC 'two spaces' )")
        self.assertEqual(server.values["olcAttributeTypes"], [b"( 1.2.10 NAME 'a' DESC 'two spaces' )"])


class TestManageSchema(unittest.TestCase):
    def test_normalize_removes_extra_whitespace(self):
        input_data = b'  ( 1.2.3.4  NAME   \'foo\' \n DESC \t "bar" )  '
        expected = b'( 1.2.3.4 NAME \'foo\' DESC "bar" )'
        self.assertEqual(manage_schema.normalize(input_data), expected)

    def test_extract_oid_from_definition(self):
        ldif = "( 1.3.6.1.4.1.99999.1 NAME 'example' DESC 'something' )"
        oid = manage_schema.extract_oid(ldif)
        self.assertEqual(oid, "1.3.6.1.4.1.99999.1")

    @patch("ldapsm.__main__.ldap.initialize")
    def test_add_new_object_class_no_double_add(self, mock_ldap_init):
        mock_conn = MagicMock()
        mock_ldap_init.return_value = mock_conn

        schema_name = "nextcloud"
        ocdef = "( 1.3.6.1.4.1.99999.2 NAME 'nextcloudUser' DESC 'Auxiliary class' AUXILIARY MAY ( nextcloudQuota ) )"
        encoded = ocdef.encode()

        mock_conn.search_s.side_effect = [
            [(f"cn={{0}}{schema_name},cn=schema,cn=config", {"dn": [b"dummy"]})],
            [(f"cn={{0}}{schema_name},cn=schema,cn=config", {"olcObjectClasses": [encoded]})],
        ]

        with patch.object(
            sys,
            "argv",
            [
                "ldapsm",
                "-s",
                "ldap://localhost",
                "-D",
                "cn=admin,dc=example,dc=org",
                "-W",
                "secret",
                "-n",
                schema_name,
                "-c",
                ocdef,
            ],
        ):
            manage_schema.main()

        mock_conn.modify_s.assert_not_called()

    @patch("ldapsm.__main__.ldap.initialize")
    def test_replace_attribute_type_same_oid(self, mock_ldap_init):
        mock_conn = MagicMock()
        mock_ldap_init.return_value = mock_conn

        schema_name = "nextcloud"
        atdef = "( 1.3.6.1.4.1.99999.1 NAME 'nextcloudQuota' DESC 'Quota for Nextcloud' SYNTAX 1.3.6.1.4.1.1466.115.121.1.27 SINGLE-VALUE )"
        encoded = atdef.encode()

        existing_attr_old = b"( 1.3.6.1.4.1.99999.1 NAME 'nextcloudQuota' DESC 'Old desc' SYNTAX 1.3.6.1.4.1.1466.115.121.1.27 )"

        mock_conn.search_s.side_effect = [
            [(f"cn={{0}}{schema_name},cn=schema,cn=config", {"dn": [b"dummy"]})],
            [(f"cn={{0}}{schema_name},cn=schema,cn=config", {"olcAttributeTypes": [existing_attr_old]})],
        ]

        with patch.object(
            sys,
            "argv",
            [
                "ldapsm",
                "-s",
                "ldap://localhost",
                "-D",
                "cn=admin,dc=example,dc=org",
                "-W",
                "secret",
                "-n",
                schema_name,
                "-a",
                atdef,
            ],
        ):
            manage_schema.main()

        mock_conn.modify_s.assert_called_once()
        args, _kwargs = mock_conn.modify_s.call_args
        self.assertIn("cn={0}nextcloud,cn=schema,cn=config", args[0])
        self.assertEqual(
            args[1],
            [
                (manage_schema.ldap.MOD_DELETE, "olcAttributeTypes", [existing_attr_old]),
                (manage_schema.ldap.MOD_ADD, "olcAttributeTypes", [encoded]),
            ],
        )


if __name__ == "__main__":
    unittest.main()
