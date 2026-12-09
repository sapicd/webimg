# -*- coding: utf-8 -*-

import ast
import io
from re import compile

from setuptools import setup


def _get_version():
    version_re = compile(r"__version__\s+=\s+(.*)")

    with open("webimg.py", "rb") as fh:
        version = ast.literal_eval(
            version_re.search(fh.read().decode("utf-8")).group(1)
        )

    return str(version)


def _get_author():
    author_re = compile(r"__author__\s+=\s+(.*)")
    mail_re = compile(r"(.*)\s<(.*)>")

    with open("webimg.py", "rb") as fh:
        author = ast.literal_eval(
            author_re.search(fh.read().decode("utf-8")).group(1)
        )
    mail = mail_re.search(author)
    return (mail.group(1), mail.group(2)) if mail else (author, None)


def _get_readme():
    with io.open("README.rst", "rt", encoding="utf8") as f:
        return f.read()


version = _get_version()
(author, email) = _get_author()
setup(
    name="sapic-webimg",
    version=version,
    author=author,
    author_email=email,
    description="Fetch images from a web page and upload them into sapic.",
    long_description=_get_readme(),
    long_description_content_type="text/x-rst",
    url="https://github.com/sapicd/webimg",
    py_modules=[
        "webimg",
    ],
    zip_safe=False,
    python_requires=">=3.10",
    #: 只用标准库：HTTP 抓取、HTML 解析与地址校验都在模块内完成。
    install_requires=[],
    classifiers=[
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.10",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
    ],
)
