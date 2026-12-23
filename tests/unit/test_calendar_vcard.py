"""calendar/vcard.py -- parsing and building VCARD bodies. No database,
no network: a round trip through vobject's real parser either works or
doesn't, which is exactly what these prove."""

from __future__ import annotations

import base64

import pytest

from mail_verdict.calendar import vcard

_SIMPLE_CARD = (
    "BEGIN:VCARD\r\n"
    "VERSION:3.0\r\n"
    "UID:contact-1\r\n"
    "FN:Anna Mueller\r\n"
    "N:Mueller;Anna;;;\r\n"
    "EMAIL;TYPE=work:anna@example.com\r\n"
    "EMAIL;TYPE=home:anna.home@example.com\r\n"
    "ORG:Example GmbH\r\n"
    "TITLE:Engineer\r\n"
    "TEL;TYPE=cell:+491701234567\r\n"
    "ADR;TYPE=work:;;Main St 1;Berlin;;10115;Germany\r\n"
    "BDAY:1990-05-04\r\n"
    "URL:https://example.com/anna\r\n"
    "NOTE:Met at a conference\r\n"
    "END:VCARD\r\n"
)


class TestParsing:
    def test_parses_every_field(self) -> None:
        parsed = vcard.parse_contact(_SIMPLE_CARD)
        assert parsed.summary == "Anna Mueller"
        assert [e.email for e in parsed.emails] == [
            "anna@example.com", "anna.home@example.com",
        ]
        assert parsed.emails[0].type == "work"
        assert parsed.organization == "Example GmbH"
        assert parsed.title == "Engineer"
        assert parsed.phones[0].number == "+491701234567"
        assert "Berlin" in parsed.addresses[0].text
        assert parsed.birthday == "1990-05-04"
        assert parsed.urls == ["https://example.com/anna"]
        assert parsed.notes == "Met at a conference"

    def test_missing_optional_fields_are_none_or_empty(self) -> None:
        bare = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:No Details\r\nN:;No Details;;;\r\nEND:VCARD\r\n"
        parsed = vcard.parse_contact(bare)
        assert parsed.summary == "No Details"
        assert parsed.emails == []
        assert parsed.organization is None
        assert parsed.birthday is None
        assert parsed.urls == []
        assert parsed.categories == []
        assert parsed.photo is None

    def test_year_less_birthday_is_kept_as_the_raw_rfc6350_shape(self) -> None:
        """A birthday with no year is a real vCard shape (`--MMDD` /
        `--MM-DD`), not a malformed one -- parsing must not reject it or
        try to coerce it into a full date server-side. Rendering it
        safely is the UI's job (see test_contacts_ui.py)."""
        card = (
            "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:No Year\r\nBDAY:--09-15\r\nEND:VCARD\r\n"
        )
        parsed = vcard.parse_contact(card)
        assert parsed.birthday == "--09-15"

    def test_categories_parse_as_a_list(self) -> None:
        card = (
            "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Cats\r\n"
            "CATEGORIES:Friend,Work\r\nEND:VCARD\r\n"
        )
        parsed = vcard.parse_contact(card)
        assert parsed.categories == ["Friend", "Work"]

    def test_multiple_urls_all_parse(self) -> None:
        card = (
            "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Multi Url\r\n"
            "URL:https://a.example.com\r\nURL:https://b.example.com\r\nEND:VCARD\r\n"
        )
        parsed = vcard.parse_contact(card)
        assert parsed.urls == ["https://a.example.com", "https://b.example.com"]


class TestPhoto:
    def test_v3_base64_encoded_photo_is_embedded(self) -> None:
        payload = base64.b64encode(b"fake-jpeg-bytes").decode()
        card = (
            "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Photo\r\n"
            f"PHOTO;ENCODING=b;TYPE=JPEG:{payload}\r\nEND:VCARD\r\n"
        )
        parsed = vcard.parse_contact(card)
        assert parsed.photo is not None
        assert parsed.photo.kind == "embedded"
        assert parsed.photo.url == f"data:image/jpeg;base64,{payload}"

    def test_v4_inline_data_uri_photo_is_not_truncated_at_its_comma(self) -> None:
        """The regression this guards: vobject's default TEXT-value
        decoding for PHOTO treats the value as a comma-separated list and
        keeps only the first field, so `PHOTO:data:image/jpeg;base64,xxx`
        parsed through vobject directly loses the entire payload after
        the comma. `parse_contact` must read PHOTO its own way."""
        payload = base64.b64encode(b"another-fake-image-payload").decode()
        card = (
            "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Photo V4\r\n"
            f"PHOTO:data:image/jpeg;base64,{payload}\r\nEND:VCARD\r\n"
        )
        parsed = vcard.parse_contact(card)
        assert parsed.photo is not None
        assert parsed.photo.kind == "embedded"
        assert parsed.photo.url == f"data:image/jpeg;base64,{payload}"

    def test_a_v4_photos_declared_type_cannot_serve_arbitrary_html(self) -> None:
        """GET /contacts/:id/photo streams extract_photo_bytes()'s mime
        straight into Content-Type with no Content-Disposition -- a
        hostile record in a shared address book (or one imported from
        somewhere) must not be able to name text/html or image/svg+xml
        and have this application serve it as same-origin markup."""
        payload = base64.b64encode(b"<script>alert(1)</script>").decode()
        card = (
            "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Hostile Photo\r\n"
            f"PHOTO:data:text/html;base64,{payload}\r\nEND:VCARD\r\n"
        )
        decoded = vcard.extract_photo_bytes(card)
        assert decoded is not None
        mime, raw = decoded
        assert mime != "text/html"
        assert mime == "application/octet-stream"  # the payload sniffs as none of the four
        assert raw == b"<script>alert(1)</script>"

    def test_a_v4_photos_declared_jpeg_type_is_still_trusted(self) -> None:
        """The fix narrows what is trusted; it must not stop trusting an
        ordinary declared type this module already produces itself."""
        payload = base64.b64encode(b"fake-jpeg-bytes").decode()
        card = (
            "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Photo\r\n"
            f"PHOTO:data:image/jpeg;base64,{payload}\r\nEND:VCARD\r\n"
        )
        decoded = vcard.extract_photo_bytes(card)
        assert decoded is not None
        assert decoded[0] == "image/jpeg"

    def test_remote_url_photo_is_never_treated_as_embedded(self) -> None:
        card = (
            "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Remote Photo\r\n"
            "PHOTO;VALUE=URI:https://example.com/photo.jpg\r\nEND:VCARD\r\n"
        )
        parsed = vcard.parse_contact(card)
        assert parsed.photo is not None
        assert parsed.photo.kind == "url"
        assert parsed.photo.url == "https://example.com/photo.jpg"

    def test_build_and_apply_round_trip_an_uploaded_photo(self) -> None:
        payload = base64.b64encode(b"uploaded-photo-bytes").decode()
        data_url = f"data:image/png;base64,{payload}"
        data = vcard.build_contact(
            summary="New Photo Contact",
            emails=[vcard.ContactEmail(email="p@example.com")],
            photo_data_url=data_url,
        )
        parsed = vcard.parse_contact(data)
        assert parsed.photo is not None
        assert parsed.photo.kind == "embedded"
        assert parsed.photo.url == data_url

        cleared = vcard.apply_contact_fields(data, photo_data_url="")
        assert vcard.parse_contact(cleared).photo is None

    def test_replacing_photo_removes_every_existing_photo_line(self) -> None:
        """A card can legally carry more than one PHOTO line -- some
        servers produce that shape. `card.photo` is vobject's singular
        accessor and only ever names the first, which would leave every
        other one behind rather than replaced."""
        first = base64.b64encode(b"first-photo").decode()
        second = base64.b64encode(b"second-photo").decode()
        card = (
            "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Multi Photo\r\n"
            f"PHOTO;ENCODING=b;TYPE=JPEG:{first}\r\n"
            f"PHOTO;ENCODING=b;TYPE=PNG:{second}\r\nEND:VCARD\r\n"
        )
        replacement = base64.b64encode(b"replacement-photo").decode()
        updated = vcard.apply_contact_fields(
            card, photo_data_url=f"data:image/png;base64,{replacement}",
        )
        photo_lines = [
            line for line in vcard._unfold_lines(updated) if line.upper().startswith("PHOTO")
        ]
        assert len(photo_lines) == 1


class TestCategories:
    def test_replacing_categories_removes_every_existing_categories_line(self) -> None:
        """Same shape as the PHOTO case above: `card.categories` only
        names the first CATEGORIES line, and a card can carry more than
        one."""
        card = (
            "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Multi Cats\r\n"
            "CATEGORIES:Friend\r\nCATEGORIES:Work\r\nEND:VCARD\r\n"
        )
        updated = vcard.apply_contact_fields(card, categories=["Only"])
        category_lines = [
            line for line in vcard._unfold_lines(updated)
            if line.upper().startswith("CATEGORIES")
        ]
        assert len(category_lines) == 1
        assert "Only" in category_lines[0]


class TestBuild:
    def test_build_contact_round_trips(self) -> None:
        data = vcard.build_contact(
            summary="New Contact",
            emails=[vcard.ContactEmail(email="new@example.com", type="work")],
            organization="Acme",
            phones=[vcard.ContactPhone(number="123456", type="cell")],
        )
        assert "BEGIN:VCARD" in data
        parsed = vcard.parse_contact(data)
        assert parsed.summary == "New Contact"
        assert parsed.emails[0].email == "new@example.com"
        assert parsed.organization == "Acme"
        assert parsed.phones[0].number == "123456"


class TestEdit:
    def test_apply_contact_fields_replaces_emails(self) -> None:
        updated = vcard.apply_contact_fields(
            _SIMPLE_CARD, emails=[vcard.ContactEmail(email="only@example.com")],
        )
        parsed = vcard.parse_contact(updated)
        assert [e.email for e in parsed.emails] == ["only@example.com"]
        # Untouched fields survive.
        assert parsed.summary == "Anna Mueller"
        assert parsed.organization == "Example GmbH"

    def test_apply_contact_fields_updates_summary_only(self) -> None:
        updated = vcard.apply_contact_fields(_SIMPLE_CARD, summary="Anna M.")
        parsed = vcard.parse_contact(updated)
        assert parsed.summary == "Anna M."
        assert len(parsed.emails) == 2

    def test_apply_contact_fields_can_clear_organization(self) -> None:
        updated = vcard.apply_contact_fields(_SIMPLE_CARD, organization="")
        parsed = vcard.parse_contact(updated)
        assert parsed.organization is None


def _card_with_photo(payload: str, *, folded: bool) -> str:
    value = (
        "\r\n ".join(payload[i:i + 75] for i in range(0, len(payload), 75))
        if folded else payload
    )
    return _SIMPLE_CARD.replace(
        "END:VCARD\r\n", f"PHOTO;ENCODING=b;TYPE=JPEG:{value}\r\nEND:VCARD\r\n",
    )


class TestAPhotoNeverReachesTheGeneralParser:
    """A card is mostly its embedded photo, and nothing reads PHOTO
    through vobject -- so the photo is removed before the parse rather
    than parsed and thrown away. Every other property has to survive
    that, including on the folded shape a real server writes."""

    def test_every_other_field_survives_a_card_carrying_a_photo(self) -> None:
        payload = base64.b64encode(b"\xff\xd8\xff" + b"x" * 4000).decode()
        for folded in (False, True):
            parsed = vcard.parse_contact(_card_with_photo(payload, folded=folded))
            assert parsed.summary == "Anna Mueller"
            assert [e.email for e in parsed.emails] == [
                "anna@example.com", "anna.home@example.com",
            ]
            assert parsed.organization == "Example GmbH"
            assert parsed.notes == "Met at a conference"
            assert parsed.photo is not None
            assert parsed.photo.kind == "embedded"

    def test_a_folded_photo_decodes_to_the_same_bytes_as_an_unfolded_one(self) -> None:
        raw = b"\xff\xd8\xff" + b"y" * 4000
        payload = base64.b64encode(raw).decode()
        for folded in (False, True):
            decoded = vcard.extract_photo_bytes(_card_with_photo(payload, folded=folded))
            assert decoded is not None
            assert decoded == ("image/jpeg", raw)

    def test_a_card_with_no_photo_is_unchanged_by_the_parse(self) -> None:
        parsed = vcard.parse_contact(_SIMPLE_CARD)
        assert parsed.photo is None
        assert parsed.summary == "Anna Mueller"


class TestDetectEmails:
    """What a scan reads off a card PostIMAP has not parsed back into the
    `emails` column yet."""

    def test_reads_every_address_off_the_card(self) -> None:
        assert vcard.detect_emails(_SIMPLE_CARD) == [
            "anna@example.com", "anna.home@example.com",
        ]

    def test_a_card_with_no_address_reads_as_empty(self) -> None:
        bare = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:No Details\r\nEND:VCARD\r\n"
        assert vcard.detect_emails(bare) == []


_PHOTO = base64.b64encode(b"\xff\xd8\xff" + b"p" * 300).decode()

# A card as Apple's Contacts app writes it: grouped properties tying a label
# or a country code to a line (item1., item2.), several TYPE parameters,
# X- properties, an escaped note and a photo.
_APPLE_CARD = (
    "BEGIN:VCARD\r\n"
    "VERSION:3.0\r\n"
    "PRODID:-//Apple Inc.//iPhone OS 17.0//EN\r\n"
    "N:Neumann;Clara;Maria;Dr.;\r\n"
    "FN:Dr. Clara Maria Neumann\r\n"
    "ORG:Acme GmbH;Sales;\r\n"
    "item1.EMAIL;type=INTERNET;type=pref:clara@example.com\r\n"
    "item1.X-ABLabel:_$!<Other>!$_\r\n"
    "TEL;type=CELL;type=VOICE;type=pref:+49 151 1234567\r\n"
    "item2.ADR;type=HOME;type=pref:PO 7;c/o Weber;Hauptstr. 1;Aachen;;52062;Germany\r\n"
    "item2.X-ABADR:de\r\n"
    "X-SOCIALPROFILE;type=twitter:x-apple:clara\r\n"
    "NOTE:Line one\\, with comma\\nLine two\r\n"
    "BDAY;VALUE=date:1990-05-17\r\n"
    f"PHOTO;ENCODING=b;TYPE=JPEG:{_PHOTO}\r\n"
    "UID:abc-123\r\n"
    "END:VCARD\r\n"
)

# vCard 4.0 as Nextcloud and Google write it: a quoted LABEL parameter holding
# separators, a street with two values, a URI-valued phone, unfolded at 75.
_V4_CARD = (
    "BEGIN:VCARD\r\n"
    "VERSION:4.0\r\n"
    "UID:urn:uuid:4fbe8971-0bc3-424c-9c26-36c3e1eff6b1\r\n"
    "FN:Ben Fischer\r\n"
    "N:Fischer;Ben;;;\r\n"
    'ADR;TYPE=work;LABEL="Ben Fischer\\nStreet 2; Floor 3\\nBerlin":;;Street 2,Floor 3;Berlin;;'
    "\r\n 10115;DE\r\n"
    "TEL;VALUE=uri;TYPE=cell:tel:+49-30-1234567\r\n"
    "EMAIL;TYPE=work:ben@example.com\r\n"
    "X-NEXTCLOUD-FIELD;X-PARAM=keep:untouched value\r\n"
    "CATEGORIES:Work,Berlin\r\n"
    "END:VCARD\r\n"
)

# What this application wrote before names were structured: the whole name
# as the family name, the whole address in the street slot.
_ONE_STRING_CARD = (
    "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:legacy-1\r\nFN:Lena Schmidt\r\n"
    "N:Lena Schmidt;;;;\r\nADR;TYPE=home:;;Ringstr. 5\\, 50667 Köln;;;;\r\n"
    "EMAIL:lena@example.com\r\nEND:VCARD\r\n"
)


def _resend(card: str) -> str:
    """Every field sent back exactly as it reads -- what a client's edit
    form does when only one of them was changed."""
    parsed = vcard.parse_contact(card, decode_photo=False)
    return vcard.apply_contact_fields(
        card, summary=parsed.summary, name=parsed.name, emails=parsed.emails,
        organization=parsed.organization or "", title=parsed.title or "", phones=parsed.phones,
        addresses=[
            vcard.ContactAddress(
                label=a.label, street=a.street, postal_code=a.postal_code, city=a.city,
                region=a.region, country=a.country,
            )
            for a in parsed.addresses
        ],
        birthday=parsed.birthday or "", urls=parsed.urls, notes=parsed.notes or "",
        categories=parsed.categories,
    )


class TestAnEditLeavesTheRestOfTheCardAsItWas:
    """Other contact apps read the same address book: whatever an edit does
    not change must reach them byte for byte."""

    def test_a_form_sent_back_unchanged_changes_no_byte(self) -> None:
        for card in (_APPLE_CARD, _V4_CARD, _ONE_STRING_CARD):
            assert _resend(card) == card

    def test_one_changed_phone_rewrites_that_line_only(self) -> None:
        for card, old in (
            (_APPLE_CARD, "TEL;type=CELL;type=VOICE;type=pref:+49 151 1234567"),
            (_V4_CARD, "TEL;VALUE=uri;TYPE=cell:tel:+49-30-1234567"),
        ):
            parsed = vcard.parse_contact(card)
            phone = parsed.phones[0]
            edited = vcard.apply_contact_fields(
                card, summary=parsed.summary, emails=parsed.emails,
                phones=[vcard.ContactPhone(number="+49 30 999", type=phone.type)],
            )
            before, _, after = card.partition(old + "\r\n")
            assert edited.startswith(before) and edited.endswith(after)
            assert vcard.parse_contact(edited).phones == [
                vcard.ContactPhone(number="+49 30 999", type=phone.type),
            ]

    def test_an_edited_address_keeps_what_ties_it_to_the_rest_of_the_card(self) -> None:
        """The group that carries Apple's country code and label, the other
        TYPE values, and the post office box and extended address nobody
        here shows."""
        parsed = vcard.parse_contact(_APPLE_CARD)
        address = parsed.addresses[0]
        edited = vcard.apply_contact_fields(
            _APPLE_CARD,
            addresses=[
                vcard.ContactAddress(
                    label=address.label, street="Domplatz 2", postal_code="52062",
                    city="Aachen", region="", country="Germany",
                ),
            ],
        )
        assert vcard._unfold_lines(edited) == [
            "item2.ADR;type=HOME;type=pref:PO 7;c/o Weber;Domplatz 2;Aachen;;52062;Germany"
            if line.startswith("item2.ADR") else line
            for line in vcard._unfold_lines(_APPLE_CARD)
        ]

    def test_a_changed_v4_address_drops_the_label_that_described_the_old_one(self) -> None:
        edited = vcard.apply_contact_fields(
            _V4_CARD,
            addresses=[
                vcard.ContactAddress(
                    label="work", street="Allee 9", postal_code="10115", city="Berlin",
                    region="", country="DE",
                ),
            ],
        )
        assert "LABEL" not in edited
        assert "X-NEXTCLOUD-FIELD;X-PARAM=keep:untouched value\r\n" in edited
        [address] = vcard.parse_contact(edited).addresses
        assert (address.street, address.city, address.postal_code, address.label) == (
            "Allee 9", "Berlin", "10115", "work",
        )

    def test_a_removed_entry_takes_only_its_own_line(self) -> None:
        card = _SIMPLE_CARD
        edited = vcard.apply_contact_fields(
            card, emails=[vcard.ContactEmail(email="anna.home@example.com", type="home")],
        )
        assert edited == card.replace("EMAIL;TYPE=work:anna@example.com\r\n", "")


def _card(*lines: str) -> str:
    """A 3.0 card holding `lines`, written the way Apple writes one."""
    return "\r\n".join(
        ["BEGIN:VCARD", "VERSION:3.0", "FN:Erika Testfrau", *lines, "UID:e-1", "END:VCARD", ""],
    )


_HOME = "item1.EMAIL;type=INTERNET;type=HOME;type=pref:erika@example.org"
_OFFICE = "item2.EMAIL;type=INTERNET:erika.buero@example.com"
_OFFICE_LABEL = "item2.X-ABLabel:Büro"
_CELL = "TEL;type=CELL;type=VOICE;type=pref:+49 151 23456789"
_WORKSHOP = "item3.TEL:+49 241 5550100"
_WORKSHOP_LABEL = "item3.X-ABLabel:Werkstatt"
_CLUB = "item4.EMAIL;type=INTERNET:erika@verein.example"
_CLUB_LABEL = "item4.X-ABLabel:Verein"


def _email(address: str, kind: str | None = "INTERNET") -> vcard.ContactEmail:
    return vcard.ContactEmail(email=address, type=kind)


class TestRemovalsAndEditsInOneSave:
    """A client sends a whole list with no ids, so the writer has to work out
    which stored line each entry it gets is. Whatever one save removes,
    edits, adds or reorders, a line that is still there keeps its own type,
    group and label, and a label whose line is gone goes with it."""

    def test_removing_the_first_email_and_correcting_the_second(self) -> None:
        card = _card(_HOME, _OFFICE, _OFFICE_LABEL)
        edited = vcard.apply_contact_fields(
            card, emails=[_email("erika.buero@example.de")],
        )
        assert edited == _card(
            "item2.EMAIL;type=INTERNET:erika.buero@example.de", _OFFICE_LABEL,
        )

    def test_removing_the_first_phone_and_correcting_the_second(self) -> None:
        card = _card(_CELL, _WORKSHOP, _WORKSHOP_LABEL)
        edited = vcard.apply_contact_fields(
            card, phones=[vcard.ContactPhone(number="+49 241 5550200")],
        )
        assert edited == _card("item3.TEL:+49 241 5550200", _WORKSHOP_LABEL)

    def test_removing_the_middle_entry_takes_its_label_along(self) -> None:
        card = _card(_HOME, _OFFICE, _OFFICE_LABEL, _CLUB, _CLUB_LABEL)
        edited = vcard.apply_contact_fields(
            card, emails=[_email("erika@example.org"), _email("erika@verein.example")],
        )
        assert edited == _card(_HOME, _CLUB, _CLUB_LABEL)

    def test_removing_one_entry_and_correcting_the_one_after_it(self) -> None:
        card = _card(_HOME, _OFFICE, _OFFICE_LABEL, _CLUB, _CLUB_LABEL)
        edited = vcard.apply_contact_fields(
            card, emails=[_email("erika@example.org"), _email("erika@verein.example.de")],
        )
        assert edited == _card(
            _HOME, "item4.EMAIL;type=INTERNET:erika@verein.example.de", _CLUB_LABEL,
        )

    def test_two_entries_corrected_at_once_each_keep_their_own_line(self) -> None:
        card = _card(_HOME, _OFFICE, _OFFICE_LABEL)
        edited = vcard.apply_contact_fields(
            card, emails=[_email("erika@example.net"), _email("erika.buero@example.de")],
        )
        assert edited == _card(
            "item1.EMAIL;type=INTERNET;type=HOME;type=pref:erika@example.net",
            "item2.EMAIL;type=INTERNET:erika.buero@example.de", _OFFICE_LABEL,
        )

    def test_swapped_entries_keep_their_lines_whole(self) -> None:
        card = _card(_HOME, _OFFICE, _OFFICE_LABEL)
        swapped = [_email("erika.buero@example.com"), _email("erika@example.org")]
        assert vcard.apply_contact_fields(card, emails=swapped) == _card(
            _OFFICE, _HOME, _OFFICE_LABEL,
        )
        swapped[0] = _email("erika.buero@example.de")
        assert vcard.apply_contact_fields(card, emails=swapped) == _card(
            "item2.EMAIL;type=INTERNET:erika.buero@example.de", _HOME, _OFFICE_LABEL,
        )

    def test_an_entry_added_where_another_was_removed_takes_nothing_of_it(self) -> None:
        card = _card(_OFFICE, _OFFICE_LABEL, _HOME)
        edited = vcard.apply_contact_fields(
            card, emails=[_email("erika@example.org"), _email("tf@firma.example", "WORK")],
        )
        assert edited == _card(_HOME, "EMAIL;TYPE=WORK:tf@firma.example")

    def test_of_two_equal_entries_the_one_left_in_place_is_kept(self) -> None:
        card = _card(_OFFICE, _OFFICE_LABEL, "EMAIL;type=INTERNET:erika.buero@example.com")
        kept = vcard.apply_contact_fields(card, emails=[_email("erika.buero@example.com")])
        assert kept == _card(_OFFICE, _OFFICE_LABEL)
        corrected = vcard.apply_contact_fields(
            card, emails=[_email("erika@neu.example"), _email("erika.buero@example.com")],
        )
        assert corrected == _card(
            "item2.EMAIL;type=INTERNET:erika@neu.example", _OFFICE_LABEL,
            "EMAIL;type=INTERNET:erika.buero@example.com",
        )

    def test_of_one_number_stored_twice_the_correction_takes_its_own_type(self) -> None:
        card = _card(
            "TEL;type=HOME:+49 241 123", "item3.TEL;type=WORK:+49 241 123", _WORKSHOP_LABEL,
        )
        edited = vcard.apply_contact_fields(
            card, phones=[vcard.ContactPhone(number="+49 241 124", type="WORK")],
        )
        assert edited == _card("item3.TEL;type=WORK:+49 241 124", _WORKSHOP_LABEL)

    def test_clearing_a_list_clears_its_labels(self) -> None:
        card = _card(_HOME, _OFFICE, _OFFICE_LABEL, _WORKSHOP, _WORKSHOP_LABEL)
        assert vcard.apply_contact_fields(card, emails=[]) == _card(
            _WORKSHOP, _WORKSHOP_LABEL,
        )

    def test_a_changed_type_replaces_the_custom_label_and_keeps_the_address_format(
        self,
    ) -> None:
        """Phones show a custom label in place of the type, so a type chosen
        here would never show beside it."""
        card = _card(
            "item5.ADR:;;Am Hafen 3;Hamburg;;20457;Deutschland", "item5.X-ABADR:de",
            "item5.X-ABLabel:Ferienwohnung",
        )
        edited = vcard.apply_contact_fields(
            card,
            addresses=[
                vcard.ContactAddress(
                    label="WORK", street="Am Hafen 3", postal_code="20457", city="Hamburg",
                    region="", country="Deutschland",
                ),
            ],
        )
        assert edited == _card(
            "item5.ADR;TYPE=WORK:;;Am Hafen 3;Hamburg;;20457;Deutschland", "item5.X-ABADR:de",
        )


class TestSeveralNotes:
    """A card may carry more than one NOTE; the API has one notes field."""

    _CARD = _card("NOTE;LANGUAGE=de:Erste Notiz", "TEL:+49 1", "NOTE:Zweite Notiz")

    def test_the_notes_field_reads_every_note(self) -> None:
        assert vcard.parse_contact(self._CARD).notes == "Erste Notiz\n\nZweite Notiz"
        assert _resend(self._CARD) == self._CARD

    def test_an_edited_note_replaces_them_all(self) -> None:
        edited = vcard.apply_contact_fields(self._CARD, notes="Erste Notiz\n\nergänzt")
        assert edited == _card("NOTE;LANGUAGE=de:Erste Notiz\\n\\nergänzt", "TEL:+49 1")
        assert vcard.apply_contact_fields(self._CARD, notes="") == _card("TEL:+49 1")


class TestStructuredNamesAndAddresses:
    def test_a_one_string_contact_reads_unsplit(self) -> None:
        parsed = vcard.parse_contact(_ONE_STRING_CARD)
        assert parsed.name == vcard.ContactName(family="Lena Schmidt")
        [address] = parsed.addresses
        assert address.text == "Ringstr. 5, 50667 Köln"
        assert address.street == "Ringstr. 5, 50667 Köln"

    def test_a_name_written_alone_sets_both_name_properties(self) -> None:
        edited = vcard.apply_contact_fields(
            _ONE_STRING_CARD, name=vcard.ContactName(given="Lena", family="Schmidt"),
        )
        parsed = vcard.parse_contact(edited)
        assert parsed.name == vcard.ContactName(given="Lena", family="Schmidt")
        assert parsed.summary == "Lena Schmidt"
        assert "N:Schmidt;Lena;;;\r\n" in edited

    def test_a_renamed_one_string_contact_keeps_its_name_properties_agreeing(self) -> None:
        edited = vcard.apply_contact_fields(_ONE_STRING_CARD, summary="Lena Schmidt-Wolf")
        assert vcard.parse_contact(edited).name == vcard.ContactName(family="Lena Schmidt-Wolf")

    def test_a_rename_leaves_a_structured_name_alone(self) -> None:
        edited = vcard.apply_contact_fields(_APPLE_CARD, summary="Clara N.")
        assert edited == _APPLE_CARD.replace(
            "FN:Dr. Clara Maria Neumann", "FN:Clara N.",
        )

    def test_an_address_sent_as_text_alone_is_written_as_one_line(self) -> None:
        edited = vcard.apply_contact_fields(
            _SIMPLE_CARD, addresses=[vcard.ContactAddress(label="home", text="Elsewhere 3")],
        )
        [address] = vcard.parse_contact(edited).addresses
        assert (address.street, address.city, address.text) == ("Elsewhere 3", "", "Elsewhere 3")

    def test_separators_and_line_breaks_in_a_value_read_back_as_written(self) -> None:
        """Commas, semicolons and backslashes are vCard syntax; a value that
        holds them must still come back as the same text."""
        note = "Gate code 4;2\\1, then\nsecond floor — ünd mehr " * 4
        name = vcard.ContactName(given="Jean, Luc", family="O'Neil; Jr", additional="a\\b")
        street = "Rue de l'Église 4; Bât. B, 2e étage"
        data = vcard.build_contact(
            summary=None, name=name, emails=[], notes=note,
            addresses=[
                vcard.ContactAddress(
                    label="home", street=street, postal_code="75001", city="Paris",
                    region="", country="France",
                ),
            ],
        )
        assert all(len(line.encode()) <= 75 for line in data.split("\r\n"))
        parsed = vcard.parse_contact(data)
        assert parsed.name == name
        assert parsed.notes == note
        assert parsed.addresses[0].street == street

    def test_a_new_contact_without_a_name_is_shown_by_what_it_has(self) -> None:
        company = vcard.build_contact(summary=None, emails=[], organization="Bäckerei Frank")
        assert vcard.parse_contact(company).summary == "Bäckerei Frank"
        address = vcard.build_contact(summary=None, emails=[vcard.ContactEmail("x@example.com")])
        assert vcard.parse_contact(address).summary == "x@example.com"

    def test_a_new_contact_with_nothing_to_show_is_refused(self) -> None:
        with pytest.raises(ValueError):
            vcard.build_contact(
                summary=None, emails=[], notes="met at the bakery",
                addresses=[vcard.ContactAddress(label="home", text="Elsewhere 3")],
            )

    def test_a_number_alone_makes_a_contact_shown_by_that_number(self) -> None:
        """FN is required, so a contact that is only a phone number shows its
        number, as DAVx5 writes such a card; a name given later replaces it,
        and the card's structured name with it."""
        data = vcard.build_contact(
            summary=None, emails=[],
            phones=[vcard.ContactPhone(number="+49 151 2345678", type="cell")],
        )
        parsed = vcard.parse_contact(data)
        assert parsed.summary == "+49 151 2345678"
        assert parsed.phones == [vcard.ContactPhone(number="+49 151 2345678", type="cell")]

        named = vcard.parse_contact(vcard.apply_contact_fields(
            data, name=vcard.ContactName(given="Lena", family="Kurz"),
        ))
        assert (named.summary, named.name) == (
            "Lena Kurz", vcard.ContactName(given="Lena", family="Kurz"),
        )
        renamed = vcard.parse_contact(vcard.apply_contact_fields(data, summary="Lena Kurz"))
        assert (renamed.summary, renamed.name) == (
            "Lena Kurz", vcard.ContactName(family="Lena Kurz"),
        )

    @pytest.mark.parametrize("cleared_name", [
        {"name": vcard.ContactName()},
        {"name": vcard.ContactName(), "summary": ""},
    ], ids=["empty name", "empty name and summary"])
    @pytest.mark.parametrize(("cleared", "shown"), [
        ({}, "Example GmbH"),
        ({"organization": ""}, "anna@example.com"),
        ({"organization": "", "emails": []}, "+491701234567"),
    ], ids=["company left", "email left", "number left"])
    def test_an_edit_clearing_the_name_shows_what_a_new_card_with_the_rest_would(
        self, cleared_name: dict[str, object], cleared: dict[str, object], shown: str,
    ) -> None:
        edited = vcard.parse_contact(
            vcard.apply_contact_fields(_SIMPLE_CARD, **cleared_name, **cleared),  # type: ignore[arg-type]
        )
        assert edited.summary == shown
        assert edited.name == vcard.ContactName()

    def test_an_edit_leaving_nothing_to_show_is_refused(self) -> None:
        with pytest.raises(ValueError):
            vcard.apply_contact_fields(
                _SIMPLE_CARD, name=vcard.ContactName(), organization="", emails=[], phones=[],
            )


class TestPhotoVersion:
    def test_the_version_follows_the_picture(self) -> None:
        first = vcard.detect_photo(_APPLE_CARD)
        assert first is not None
        unchanged = vcard.detect_photo(_resend(_APPLE_CARD))
        assert unchanged is not None and unchanged.version == first.version
        replaced = vcard.apply_contact_fields(
            _APPLE_CARD,
            photo_data_url="data:image/png;base64," + base64.b64encode(b"\x89PNG other").decode(),
        )
        second = vcard.detect_photo(replaced)
        assert second is not None and second.version != first.version

    def test_a_v4_card_gets_its_photo_as_a_data_uri(self) -> None:
        payload = base64.b64encode(b"\xff\xd8\xff new").decode()
        edited = vcard.apply_contact_fields(
            _V4_CARD, photo_data_url=f"data:image/jpeg;base64,{payload}",
        )
        assert "ENCODING" not in edited
        assert vcard.extract_photo_bytes(edited) == ("image/jpeg", b"\xff\xd8\xff new")


class TestCustomLabels:
    """A label that is no standard TYPE is written the way Apple's Contacts,
    DAVx5 and Nextcloud's Contacts write one -- the line in a group, the
    label beside it as X-ABLabel -- and read back from any of them."""

    def test_a_custom_label_reads_from_each_apps_own_shape(self) -> None:
        card = _card(
            "item1.TEL;type=pref:+49 241 1",
            "item1.X-ABLabel:Ski hut",
            "item2.X-ABLabel:Ferienhaus",
            "item2.TEL:+49 241 2",
            "nextcloud1.TEL;TYPE=WORK:+49 241 3",
            "nextcloud1.x-ablabel:Assistant",
            "item3.EMAIL;type=INTERNET;type=pref:erika@example.org",
            "item3.X-ABLabel:_$!<Other>!$_",
            "EMAIL;type=INTERNET;type=WORK;type=pref:e.t@firma.example",
            "item4.ADR:;;Am Hafen 3;Hamburg;;20457;Deutschland",
            "item4.X-ABLabel:Ferienwohnung",
        )
        parsed = vcard.parse_contact(card)
        assert [p.type for p in parsed.phones] == ["Ski hut", "Ferienhaus", "Assistant"]
        assert [e.type for e in parsed.emails] == ["Other", "WORK"]
        assert parsed.addresses[0].label == "Ferienwohnung"
        assert _resend(card) == card

    def test_a_new_entry_with_a_custom_label_is_grouped_with_it(self) -> None:
        card = _card(_HOME, _OFFICE, _OFFICE_LABEL, _CELL)
        edited = vcard.apply_contact_fields(
            card, phones=[
                vcard.ContactPhone(number="+49 151 23456789", type="CELL"),
                vcard.ContactPhone(number="+43 5412 1234", type="Ski hut, upstairs"),
                vcard.ContactPhone(number="+49 241 9", type="work"),
            ],
        )
        assert edited == _card(
            _HOME, _OFFICE, _OFFICE_LABEL, _CELL,
            "item3.TEL:+43 5412 1234", "item3.X-ABLabel:Ski hut\\, upstairs",
            "TEL;TYPE=work:+49 241 9",
        )
        assert [p.type for p in vcard.parse_contact(edited).phones] == [
            "CELL", "Ski hut, upstairs", "work",
        ]

    def test_a_standard_type_turned_custom_keeps_the_rest_of_the_line(self) -> None:
        card = _card(_HOME, _CELL)
        edited = vcard.apply_contact_fields(
            card, phones=[vcard.ContactPhone(number="+49 151 23456789", type="Assistant")],
        )
        assert edited == _card(
            _HOME, "item2.TEL:+49 151 23456789", "item2.X-ABLabel:Assistant",
        )

    def test_a_renamed_custom_label_is_rewritten_where_it_stands(self) -> None:
        card = _card("item2.X-ABLabel:Ferienhaus", "item2.TEL:+49 241 2", _HOME)
        edited = vcard.apply_contact_fields(
            card, phones=[vcard.ContactPhone(number="+49 241 2", type="Bootshaus")],
        )
        assert edited == _card("item2.X-ABLabel:Bootshaus", "item2.TEL:+49 241 2", _HOME)

    def test_what_a_client_read_before_labels_were_read_changes_nothing(self) -> None:
        """A client still holding a line's old reading -- its first TYPE, or
        no type -- and sending it back must not wipe the label."""
        card = _card(
            _HOME, _OFFICE, _OFFICE_LABEL, _WORKSHOP, _WORKSHOP_LABEL,
            "item5.TEL;type=pref:+49 241 1", "item5.X-ABLabel:Ski hut",
        )
        edited = vcard.apply_contact_fields(
            card,
            emails=[_email("erika@example.org"), _email("erika.buero@example.com")],
            phones=[
                vcard.ContactPhone(number="+49 241 5550100"),
                vcard.ContactPhone(number="+49 241 1", type="pref"),
            ],
        )
        assert edited == card
        corrected = vcard.apply_contact_fields(
            card, emails=[_email("erika@example.org"), _email("erika.buero@example.de")],
        )
        assert corrected == card.replace(
            "erika.buero@example.com", "erika.buero@example.de",
        )


class TestYearLessBirthdays:
    """vCard 4.0 writes a birthday without a year as `--MMDD`; 3.0 has no
    such date, and Apple's, DAVx5's and Nextcloud's cards put it in a year
    named by X-APPLE-OMIT-YEAR (1604 by Apple and DAVx5)."""

    _APPLE = _card("BDAY;X-APPLE-OMIT-YEAR=1604:1604-04-15")
    _NEXTCLOUD_3 = _card("BDAY;X-APPLE-OMIT-YEAR=1990:1990-04-15")
    _V4_BASIC = "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:N\r\nBDAY:--0415\r\nEND:VCARD\r\n"
    _V4_EXTENDED = "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:N\r\nBDAY:--04-15\r\nEND:VCARD\r\n"

    def test_every_form_reads_as_a_day_without_a_year_and_resends_unchanged(self) -> None:
        for card in (self._APPLE, self._NEXTCLOUD_3, self._V4_BASIC, self._V4_EXTENDED):
            assert vcard.parse_contact(card).birthday == "--04-15"
            assert _resend(card) == card
            for sent in ("--04-15", "--0415", "1604-04-15"):
                assert vcard.apply_contact_fields(card, birthday=sent) == card
        dated = _card("BDAY:1990-04-15")
        assert vcard.parse_contact(dated).birthday == "1990-04-15"
        assert vcard.apply_contact_fields(dated, birthday="1990-04-15") == dated

    def test_a_changed_day_is_written_in_the_cards_own_form(self) -> None:
        assert vcard.apply_contact_fields(self._APPLE, birthday="--03-03") == _card(
            "BDAY;X-APPLE-OMIT-YEAR=1604:1604-03-03",
        )
        assert vcard.apply_contact_fields(self._V4_EXTENDED, birthday="--03-03") == (
            self._V4_EXTENDED.replace("BDAY:--04-15", "BDAY:--0303")
        )
        assert vcard.apply_contact_fields(self._APPLE, birthday="1990-03-03") == _card(
            "BDAY:1990-03-03",
        )
        fresh = vcard.build_contact(summary="Neu", emails=[], birthday="--12-24")
        assert "\r\nBDAY;X-APPLE-OMIT-YEAR=1604:1604-12-24\r\n" in fresh
        assert vcard.parse_contact(fresh).birthday == "--12-24"
