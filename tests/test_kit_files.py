"""pipeline/kit_files.py: where one posting's apply kit lives. The key is the
posting's, however its link is spelled — and the role's too when the link is a
careers page several openings can share — and it is a fixed charset, so a path
built from it cannot leave the kits folder."""

import pytest

from pipeline import kit_files


LINKEDIN = [
    "https://www.linkedin.com/jobs/view/4012345678",
    "https://www.linkedin.com/jobs/view/4012345678/?trackingId=abc&refId=def",
    "https://www.linkedin.com/comm/jobs/view/4012345678",
    "https://www.linkedin.com/jobs/search/?currentJobId=4012345678&keywords=x",
]
INDEED = [
    "https://www.indeed.com/viewjob?jk=abc123def456",
    "https://www.indeed.com/viewjob?jk=abc123def456&from=serp&vjs=3",
    "https://www.indeed.com/jobs?q=x&vjk=abc123def456",
]


CAREERS = "https://careers.acme.example/jobs"     # a page several openings share


class TestKitKey:
    @pytest.mark.parametrize("spellings", [LINKEDIN, INDEED], ids=["linkedin", "indeed"])
    def test_every_spelling_of_a_posting_is_one_kit(self, spellings):
        assert len({kit_files.kit_key(u, "Analyst") for u in spellings}) == 1

    def test_a_careers_page_ignores_case_in_its_host_and_a_trailing_slash(self):
        assert (kit_files.kit_key("https://Careers.Acme.example/jobs/123/", "Analyst")
                == kit_files.kit_key("https://careers.acme.example/jobs/123", "Analyst"))

    def test_two_postings_at_one_company_are_two_kits(self):
        assert (kit_files.kit_key("https://www.linkedin.com/jobs/view/1", "Analyst")
                != kit_files.kit_key("https://www.linkedin.com/jobs/view/2", "Analyst"))

    def test_two_openings_on_one_careers_page_are_two_kits(self):
        """Keyed by the link alone, the second opening's build tailored to the
        first one's saved description and was answered with its build."""
        assert kit_files.kit_key(CAREERS, "Data Analyst") != kit_files.kit_key(CAREERS, "Engineer")
        # One opening, however its title's case and spacing are written.
        assert (kit_files.kit_key(CAREERS + "/", " data  ANALYST ")
                == kit_files.kit_key(CAREERS, "Data Analyst"))

    @pytest.mark.parametrize("url", [LINKEDIN[0], INDEED[0]], ids=["linkedin", "indeed"])
    def test_a_job_boards_posting_is_its_own_kit_whatever_the_title(self, url):
        """A board's key names one posting, so its kit does not move when the
        row's title is spelled another way."""
        assert kit_files.kit_key(url, "Data Analyst") == kit_files.kit_key(url, "Analyst II")

    def test_it_is_sixteen_hex_characters(self):
        for url in LINKEDIN + INDEED + ["https://example.com/../../etc/passwd"]:
            assert kit_files.KEY_RE.match(kit_files.kit_key(url, "../../x"))

    def test_no_link_is_no_kit(self):
        with pytest.raises(ValueError):
            kit_files.kit_key("", "Analyst")
        with pytest.raises(ValueError):
            kit_files.kit_key("   ", "Analyst")


class TestKitDir:
    def test_it_stays_under_the_kits_folder(self, tmp_path):
        folder = kit_files.kit_dir(tmp_path, "https://example.com/../../../etc/passwd", "../..")
        assert folder.parent == tmp_path / "output" / "kits"
        assert folder.resolve().is_relative_to((tmp_path / "output" / "kits").resolve())

    @pytest.mark.parametrize("key", [
        "0123456789abcdef\n", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0",
        "../../etc/passwd", "..", "", None, "0123456789abcdeg",
    ])
    def test_a_key_from_a_browser_is_only_a_kit_key(self, tmp_path, key):
        (tmp_path / "output" / "kits" / "0123456789abcdef").mkdir(parents=True)
        assert kit_files.dir_for_key(tmp_path, key) is None
        assert not (isinstance(key, str) and kit_files.KEY_RE.match(key))

    def test_the_key_pattern_is_anchored_at_the_very_end(self):
        """`$` also matches before a trailing newline; \\Z does not. Asked of the
        pattern itself, since a folder check would refuse that key anyway."""
        assert kit_files.KEY_RE.match("0123456789abcdef")
        assert not kit_files.KEY_RE.match("0123456789abcdef\n")

    def test_a_kit_key_names_its_folder_when_it_exists(self, tmp_path):
        key = "0123456789abcdef"
        assert kit_files.dir_for_key(tmp_path, key) is None
        (tmp_path / "output" / "kits" / key).mkdir(parents=True)
        assert kit_files.dir_for_key(tmp_path, key) == tmp_path / "output" / "kits" / key


class TestFiles:
    URL = "https://www.linkedin.com/jobs/view/1"

    def test_a_marker_round_trips_stripped(self, tmp_path):
        path = tmp_path / "x" / "resume.pdf.role"
        kit_files.write_marker(path, "Engineer\nguidance abc\n")
        assert kit_files.read_marker(path) == "Engineer\nguidance abc"
        assert kit_files.read_marker(tmp_path / "missing") == ""

    def test_a_marker_is_written_atomically(self, tmp_path, monkeypatch):
        from pipeline import _batch_common
        seen = []
        real = _batch_common.atomic_write_text
        monkeypatch.setattr(kit_files, "atomic_write_text",
                            lambda path, text, **kw: seen.append(path) or real(path, text, **kw))
        kit_files.write_marker(tmp_path / "m", "Role")
        assert seen == [tmp_path / "m"]

    def test_save_jd_keeps_it_for_every_spelling(self, tmp_path):
        assert kit_files.save_jd(tmp_path, self.URL, "Analyst", "  The description.  ")
        assert kit_files.read_jd(tmp_path, self.URL + "/?trackingId=x",
                                 "Analyst") == "The description."
        assert (kit_files.kit_dir(tmp_path, self.URL, "Analyst") / kit_files.JD_TXT).is_file()

    def test_each_opening_on_a_careers_page_keeps_its_own_description(self, tmp_path):
        """It used to be one jd.txt per link: the second Add-Job's description
        replaced the first's, and the first role's kit tailored to it."""
        assert kit_files.save_jd(tmp_path, CAREERS, "Data Analyst", "ANALYST JD")
        assert kit_files.save_jd(tmp_path, CAREERS + "/", "Engineer", "ENGINEER JD")
        assert kit_files.read_jd(tmp_path, CAREERS, "Data Analyst") == "ANALYST JD"
        assert kit_files.read_jd(tmp_path, CAREERS, "Engineer") == "ENGINEER JD"

    def test_save_jd_is_best_effort(self, tmp_path, capsys):
        assert kit_files.save_jd(tmp_path, self.URL, "Analyst", "   ") is False
        assert kit_files.save_jd(tmp_path, "", "Analyst", "text") is False
        blocker = tmp_path / "output"
        blocker.write_text("a file where the folder would go", encoding="utf-8")
        assert kit_files.save_jd(tmp_path, self.URL, "Analyst", "text") is False
        assert "could not keep the job description" in capsys.readouterr().out
        assert kit_files.read_jd(tmp_path, "", "Analyst") == ""

    def test_replace_marked_drops_the_old_marker_first(self, tmp_path):
        """Whatever stops it part-way, the new file is never left beside the
        marker naming the old one's role."""
        marker, target = tmp_path / "cover.md.role", tmp_path / "cover.md"
        kit_files.write_marker(marker, "Backend Engineer")
        seen = []

        def replace():
            seen.append(marker.exists())
            target.write_text("THE DATA ENGINEER'S LETTER", encoding="utf-8")
            raise OSError("disk full")
        with pytest.raises(OSError):
            kit_files.replace_marked(marker, replace, "Data Engineer")
        assert seen == [False] and not marker.exists()
        kit_files.replace_marked(marker, lambda: None, "Data Engineer")
        assert kit_files.read_marker(marker) == "Data Engineer"

    def test_kit_json_round_trips_and_a_bad_one_is_empty(self, tmp_path):
        kit_files.write_kit_json(tmp_path, {"company": "Acmé", "jd_source": "queue"})
        assert kit_files.read_kit_json(tmp_path) == {"company": "Acmé", "jd_source": "queue"}
        (tmp_path / kit_files.KIT_JSON).write_text("[1, 2]", encoding="utf-8")
        assert kit_files.read_kit_json(tmp_path) == {}
        (tmp_path / kit_files.KIT_JSON).write_text("{", encoding="utf-8")
        assert kit_files.read_kit_json(tmp_path) == {}
        assert kit_files.read_kit_json(tmp_path / "none") == {}
