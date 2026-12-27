# Agentic development instructions for Jihanki

 * Protect the modular nature of the platform - Jihanki is designed to be easily expandable using modules.
 * As a general rule, all functions deserve docstrings quickly explaining what they do. They should not explain what task caused them to be written, but rather objectively explain what happens
 * We do not care about backwards compatability, especially in rq-related things. Assume the system is updated by shutting everything down first.
 * New features warrant tests.
 * Bugfixes deserve regression tests. New behavior does not warrant regresssion tests to ensure the old behavior is gone.
 
