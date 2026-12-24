//! The library of the async composition: every `async fn` here is lifted with a callback.
wit_bindgen::generate!({ path: "../wit", world: "shelf-w" });

use exports::demo::shop::shelf::{Book, BookBorrow, Guest, GuestBook, Tally};
use wit_bindgen::rt::async_support::StreamReader;

struct Shelf;
struct Bound {
    title: String,
    pages: u32,
}

/// Waits by handing the turn on until the time has come.
async fn nap(ms: u32) {
    let t = std::time::Instant::now();
    while t.elapsed().as_millis() < ms as u128 {
        wit_bindgen::yield_async().await;
    }
}

impl GuestBook for Bound {
    fn new(title: String, pages: u32) -> Self {
        Bound { title, pages }
    }
    fn title(&self) -> String {
        self.title.clone()
    }
    async fn read(&self) -> u32 {
        for _ in 0..self.pages {
            wit_bindgen::yield_async().await;
        }
        self.pages * 100 + self.title.len() as u32
    }
}

impl Guest for Shelf {
    type Book = Bound;

    async fn count(mut text: StreamReader<u8>) -> Tally {
        let (mut words, mut bytes, mut longest, mut word) = (0, 0, String::new(), String::new());
        while let Some(b) = text.next().await {
            bytes += 1;
            if b.is_ascii_whitespace() {
                words += !word.is_empty() as u32;
                if word.len() > longest.len() {
                    longest = std::mem::take(&mut word);
                }
                word.clear();
            } else {
                word.push(b as char);
            }
        }
        words += !word.is_empty() as u32;
        Tally { words, bytes, longest }
    }

    async fn titles(books: Vec<BookBorrow<'_>>) -> StreamReader<String> {
        let all: Vec<String> = books.iter().map(|b| b.get::<Bound>().title.clone()).collect();
        let (mut tx, rx) = wit_stream::new();
        // (goes on after the function has returned)
        wit_bindgen::spawn_local(async move {
            for t in all {
                nap(2).await;
                tx.write_all(vec![t]).await;
            }
        });
        rx
    }

    async fn find(title: String, delay: u32) -> Result<Book, String> {
        nap(delay).await;
        if title.is_empty() { Err("no title".into()) } else { Ok(Book::new(Bound { title, pages: delay })) }
    }
}

export!(Shelf);
